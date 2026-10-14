"""行业分类 PIT（``industry_class_pit``）—— 建表 / 时点查询 / 写入 契约护栏。

工单 ③-1：为「行业前视」修复提供数据底座。
* 表 ``industry_class_pit``：保留申万分类的 ``start_date``（分类生效日）时间维度；
* ``insert_industry_class_pit``：全量替换写入（幂等）；
* ``get_industry_stocks_asof`` / ``get_industry_class_asof``：按 ``as_of`` 做时点还原。

🔴 本文件**绝不连生产库**：全部用例在临时/内存 DuckDB 上跑，并把
``data.database.get_connection`` monkeypatch 成指向该临时连接，确保零生产库读写、零网络。

🔴 证伪力（把下列实现回退，对应断言必变红 —— 请勿删除这些用例）
--------------------------------------------------------------------------------
* 把 ``get_industry_stocks_asof`` 的 ``ROW_NUMBER() ... ORDER BY start_date DESC`` 改成
  ``ASC`` → 每个 symbol 取到**最早**一条分类而非 as_of 时点最近的一条
  → ``test_asof_industry_switch`` / ``test_asof_bank_after_change`` 变红。
* 去掉 ``WHERE start_date <= ?`` 过滤 → 早于任何 start_date 的 as_of 也会命中
  → ``test_asof_before_any_start_returns_empty`` 变红。
* 把 ``industry_name = ?`` 改成子串匹配（``LIKE '%'||?||'%'``）→ 「电子」误命中「电子服务」
  → ``test_asof_exact_match_not_substring`` 变红。
* 把 ``insert_industry_class_pit`` 的 ``DELETE``+显式列写入回退为追加
  → ``test_insert_is_idempotent`` 行数翻倍、变红。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import data.database as dbmod  # noqa: E402

# ``industry_class_pit`` 的物理列顺序（照抄 data/database.py::_ensure_tables 的 DDL 声明）。
_DDL_COLUMNS = ["symbol", "start_date", "industry_code",
                "industry_name", "update_time", "updated_at"]

# 合成数据：三个 symbol，覆盖「换行业」「子串行业名」「as_of 早于全部」三种情形。
# (symbol, start_date, industry_code, industry_name, update_time)
_ROWS = [
    ("600000", "2015-01-01", "801080", "电子",     "2015-01-01 00:00:00"),
    ("600000", "2020-06-01", "801750", "计算机",   "2020-06-01 00:00:00"),
    ("000001", "2018-01-01", "801750", "计算机",   "2018-01-01 00:00:00"),
    ("000001", "2022-01-01", "801780", "银行",     "2022-01-01 00:00:00"),
    ("300750", "2021-01-01", "801089", "电子服务", "2021-01-01 00:00:00"),
]

_SEED_COLS = ["symbol", "start_date", "industry_code", "industry_name", "update_time"]


class _KeepOpen:
    """包装真实连接，``close()`` 置空。

    让被测函数内部的 ``finally: conn.close()`` **不**关闭共享的临时连接（否则同一用例里
    第二次调用会拿到已关闭连接）。
    """

    def __init__(self, raw):
        self._raw = raw

    def __getattr__(self, name):
        return getattr(self._raw, name)

    def close(self):        # noqa: D401 - 有意 no-op
        pass


def _seed_df() -> pd.DataFrame:
    """五条合成 PIT 记录（列名与表一致）。"""
    return pd.DataFrame(_ROWS, columns=_SEED_COLS)


def _patch_conn(monkeypatch, con) -> None:
    """把 ``data.database.get_connection`` 指向临时连接（两参 / 关键字皆兼容）。"""
    monkeypatch.setattr(dbmod, "get_connection", lambda *a, **k: _KeepOpen(con))


def _make_pit_db():
    """建一个内存库并跑 ``_ensure_tables``（表结构就绪），返回裸连接。"""
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect(":memory:")
    dbmod._ensure_tables(con)
    return con


# ══════════════════════════ 1. 建表契约（列序 / PK / 索引） ══════════════════════════

def test_ddl_columns_and_pk(tmp_path):
    """建表后有 6 列；物理列顺序与 DDL 声明一致；PK=(symbol, start_date)；二级索引存在。"""
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect(str(tmp_path / "schema.duckdb"))
    try:
        dbmod._ensure_tables(con)
        info = con.execute("PRAGMA table_info('industry_class_pit')").fetchall()
        # 行结构：(cid, name, type, notnull, dflt_value, pk)
        assert [r[1] for r in info] == _DDL_COLUMNS, "物理列顺序必须与 DDL 声明一致"
        assert len(info) == 6

        # 行结构：(cid, name, type, notnull, dflt_value, pk)；duckdb 1.5.4 的 pk 是布尔标志。
        # info 天然按 cid 升序 → 过滤 pk 后仍保持 DDL 中的主键**顺序**。
        pk_cols = [r[1] for r in info if r[5]]
        assert pk_cols == ["symbol", "start_date"], "主键必须是 (symbol, start_date)"

        notnull = {r[1]: r[3] for r in info}
        assert notnull["symbol"] and notnull["start_date"], "symbol / start_date 必须 NOT NULL"
        assert not notnull["industry_code"] and not notnull["industry_name"]

        idx_names = [r[0] for r in con.execute(
            "SELECT index_name FROM duckdb_indexes()").fetchall()]
        assert "idx_icp_ind_date" in idx_names, f"缺少二级索引 idx_icp_ind_date：{idx_names}"
    finally:
        con.close()


# ══════════════════════════ 2. 时点查询语义（PIT） ══════════════════════════

def test_asof_picks_latest_le_start_date(monkeypatch):
    """as_of 落在某段内 → 命中该段；600000 于 2020-06 才切走，2019 仍属「电子」。"""
    con = _make_pit_db()
    try:
        _patch_conn(monkeypatch, con)
        assert dbmod.insert_industry_class_pit(_seed_df()) == 5
        assert dbmod.get_industry_stocks_asof("电子", "2019-01-01") == ["600000"]
    finally:
        con.close()


def test_asof_industry_switch(monkeypatch):
    """同一 symbol 先后属两行业：切换前命中第一个、切换后命中第二个。"""
    con = _make_pit_db()
    try:
        _patch_conn(monkeypatch, con)
        dbmod.insert_industry_class_pit(_seed_df())
        # 切换后（2020-06 起 600000 = 计算机，000001 自 2018 起即计算机）
        assert dbmod.get_industry_stocks_asof("计算机", "2021-01-01") == ["000001", "600000"]
        # 切换前（2019 时 600000 仍属电子）
        assert dbmod.get_industry_stocks_asof("计算机", "2019-01-01") == ["000001"]
    finally:
        con.close()


def test_asof_bank_after_change(monkeypatch):
    """000001 于 2022-01-01 才切到「银行」；此前查银行不应命中。"""
    con = _make_pit_db()
    try:
        _patch_conn(monkeypatch, con)
        dbmod.insert_industry_class_pit(_seed_df())
        assert dbmod.get_industry_stocks_asof("银行", "2023-01-01") == ["000001"]
        assert dbmod.get_industry_stocks_asof("银行", "2021-01-01") == []
    finally:
        con.close()


def test_asof_before_any_start_returns_empty(monkeypatch):
    """as_of 早于某 symbol 的任何 start_date → 该 symbol 不返回；早于全部 → 空。"""
    con = _make_pit_db()
    try:
        _patch_conn(monkeypatch, con)
        dbmod.insert_industry_class_pit(_seed_df())
        assert dbmod.get_industry_stocks_asof("电子", "2010-01-01") == []
        assert dbmod.get_industry_class_asof("600000", "2010-01-01") is None
    finally:
        con.close()


def test_asof_exact_match_not_substring(monkeypatch):
    """精确等值匹配：「电子」不得因子串误命中「电子服务」（区分 legacy LIKE 分支）。"""
    con = _make_pit_db()
    try:
        _patch_conn(monkeypatch, con)
        dbmod.insert_industry_class_pit(_seed_df())
        # 2023 时点：600000=计算机、000001=银行、300750=电子服务 → 无一等于「电子」
        assert dbmod.get_industry_stocks_asof("电子", "2023-01-01") == []
        # 子串查询不得命中「电子服务」
        assert "300750" not in dbmod.get_industry_stocks_asof("电子", "2023-01-01")
        # 而精确名「电子服务」命中 300750
        assert dbmod.get_industry_stocks_asof("电子服务", "2023-01-01") == ["300750"]
    finally:
        con.close()


def test_get_industry_class_asof(monkeypatch):
    """便捷函数：单票时点行业名；切换点前后不同；未知票 → None。"""
    con = _make_pit_db()
    try:
        _patch_conn(monkeypatch, con)
        dbmod.insert_industry_class_pit(_seed_df())
        assert dbmod.get_industry_class_asof("600000", "2019-01-01") == "电子"
        assert dbmod.get_industry_class_asof("600000", "2021-01-01") == "计算机"
        assert dbmod.get_industry_class_asof("999999", "2021-01-01") is None
    finally:
        con.close()


def test_missing_table_returns_empty(monkeypatch):
    """表不存在 → 查询返回 ``[]`` / ``None``（不抛异常）。"""
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect(":memory:")          # 故意不跑 _ensure_tables
    try:
        _patch_conn(monkeypatch, con)
        assert dbmod.get_industry_stocks_asof("电子", "2021-01-01") == []
        assert dbmod.get_industry_class_asof("600000", "2021-01-01") is None
    finally:
        con.close()


# ══════════════════════════ 3. 写入契约（全量替换 / 归一 / 空 df） ══════════════════════════

def test_insert_is_idempotent(monkeypatch):
    """全量替换语义：连插两次仍是 5 行（不是追加成 10 行）。"""
    con = _make_pit_db()
    try:
        _patch_conn(monkeypatch, con)
        assert dbmod.insert_industry_class_pit(_seed_df()) == 5
        assert dbmod.insert_industry_class_pit(_seed_df()) == 5
        n = con.execute("SELECT COUNT(*) FROM industry_class_pit").fetchone()[0]
        assert n == 5
    finally:
        con.close()


def test_insert_normalizes_symbol(monkeypatch):
    """``symbol`` 归一：去空白 + 6 位零填充（短码 / 带空格都要写成标准 6 位）。"""
    con = _make_pit_db()
    try:
        _patch_conn(monkeypatch, con)
        df = pd.DataFrame(
            [("1", "2015-01-01", "801780", "银行", None),
             ("  600000 ", "2015-01-01", "801080", "电子", None)],
            columns=_SEED_COLS,
        )
        assert dbmod.insert_industry_class_pit(df) == 2
        syms = [r[0] for r in con.execute(
            "SELECT DISTINCT symbol FROM industry_class_pit ORDER BY symbol").fetchall()]
        assert syms == ["000001", "600000"]
    finally:
        con.close()


def test_insert_empty_df_returns_zero_keeps_rows(monkeypatch):
    """空 ``df`` → 返回 0 且**不**触发全量删除（已有数据仍在）。"""
    con = _make_pit_db()
    try:
        _patch_conn(monkeypatch, con)
        assert dbmod.insert_industry_class_pit(_seed_df()) == 5
        assert dbmod.insert_industry_class_pit(pd.DataFrame()) == 0
        assert dbmod.get_industry_stocks_asof("电子", "2019-01-01") == ["600000"]
    finally:
        con.close()


if __name__ == "__main__":       # pragma: no cover - 手动自检入口
    import subprocess
    raise SystemExit(subprocess.call([sys.executable, "-m", "pytest", __file__, "-q"]))
