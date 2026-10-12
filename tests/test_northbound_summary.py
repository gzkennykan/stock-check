"""M14 —— ``northbound_summary``（沪深港通当日市场汇总）防回退守卫。

纯 monkeypatch / 临时内存库：**不联网、不写生产库**。

根因（为什么必须有这个文件）
----------------------------
``fetch_northbound_summary()`` 曾把**两个互不相干的实体**塞进同一个函数：

* DB 分支读 ``northbound_flow`` —— 1 行/日的北向**总成交额**，全英文物理列；
* API 分支读 ``ak.stock_hsgt_fund_flow_summary_em()`` —— 4 行/日的沪深港通**市场汇总**，13 中文列。

两者**无一列可互相推导** ⇒ 「统一列名」治不了本，只能拆实体：汇总建独立表
``northbound_summary``（PK = ``(trade_date, board)``）。

🔴 证伪力映射（把下列实现改坏，对应断言必变红 —— 请勿删除这些用例）
--------------------------------------------------------------------
* ``_db_rows_to_summary`` 去掉归一（直接返回物理列）
    → ``test_branches_have_identical_columns`` 变红（两支列名漂移）。
* 去掉 ``fetch_northbound_summary`` 的新鲜度判据（回到「非空即 return」）
    → ``test_stale_db_falls_back_to_api`` 变红。
* DB 已最新时仍去拉 API
    → ``test_fresh_db_skips_api`` 变红（白耗网络）。
* ``_summary_rows_for_db`` 改成「只保留表内列」（静默丢弃缺列）
    → ``test_missing_optional_col_is_not_silently_dropped`` 变红。
* ``insert_northbound_summary`` 缺 PK 列不再响亮失败
    → ``test_missing_board_raises`` 变红。
* ``insert_northbound_summary`` 只 UPSERT 不先 DELETE（被挤出窗口的旧成员残留）
    → ``test_replace_is_set_equal`` 变红（集合不再等于新批）。
* ``tabs/tab12_northbound.py`` 的 rename 键漂移出 ``_SUMMARY_COLUMNS``
    → ``test_ui_mapping_keys_subset_of_canonical`` 变红。
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

import duckdb
import pandas as pd
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import data.database as db
import data.northbound as nb

_TAB12 = _ROOT / "tabs" / "tab12_northbound.py"
_DAY = "2026-10-09"

# 新表物理列（不含 updated_at —— 由 DDL 默认值填充；get_* 会 SELECT * 带出 updated_at）。
_PHYS_COLS = (
    "trade_date", "board", "channel", "direction", "status_code", "net_buy",
    "net_inflow", "balance", "up_count", "flat_count", "down_count",
    "related_index", "index_pct",
)


# ───────────────────────────── 桩数据 ─────────────────────────────

def _ak_df(day: str = _DAY) -> pd.DataFrame:
    """真实 13 个中文列的 akshare 汇总 df（北向 2 行 + 南向 2 行）。"""
    return pd.DataFrame([
        {"交易日": day, "类型": "沪港通", "板块": "沪股通", "资金方向": "北向",
         "交易状态": 3, "成交净买额": 12.3, "资金净流入": 0.0, "当日资金余额": 0.0,
         "上涨数": 960, "持平数": 31, "下跌数": 653,
         "相关指数": "上证指数", "指数涨跌幅": 0.05},
        {"交易日": day, "类型": "深港通", "板块": "深股通", "资金方向": "北向",
         "交易状态": 3, "成交净买额": 5.6, "资金净流入": 0.0, "当日资金余额": 0.0,
         "上涨数": 1148, "持平数": 32, "下跌数": 706,
         "相关指数": "深证成指", "指数涨跌幅": 0.17},
        {"交易日": day, "类型": "沪港通", "板块": "港股通(沪)", "资金方向": "南向",
         "交易状态": 3, "成交净买额": -23.3, "资金净流入": 420.0, "当日资金余额": 0.0,
         "上涨数": 447, "持平数": 28, "下跌数": 192,
         "相关指数": "恒生指数", "指数涨跌幅": 1.79},
        {"交易日": day, "类型": "深港通", "板块": "港股通(深)", "资金方向": "南向",
         "交易状态": 3, "成交净买额": 26.2, "资金净流入": 420.0, "当日资金余额": 0.0,
         "上涨数": 447, "持平数": 28, "下跌数": 192,
         "相关指数": "恒生指数", "指数涨跌幅": 1.79},
    ])


def _db_phys_df(day: str = _DAY) -> pd.DataFrame:
    """伪造 ``get_northbound_summary_db()`` 的返回：物理列（含 ``updated_at``）。

    ⚠️ 局部变量**不得**命名为 ``ak``：``tests/test_akshare_api_names_exist.py`` 会 AST 扫描
    全仓的 ``ak.<attr>`` 调用并校验其为真实 akshare 接口 —— ``ak.rename(...)`` 会被误判成
    「接口名漂移」（实测让该守卫变红）。故此处用 ``src``。
    """
    src = _ak_df(day)
    phys = src.rename(columns=nb._SUMMARY_TO_DB)
    phys["updated_at"] = pd.Timestamp("2026-10-09 18:00:00")
    return phys


def _key_set(df: pd.DataFrame) -> set[tuple[str, str]]:
    """``(交易日, 板块)`` 集合（归一到 ISO 日期字符串，供铁律 12 的集合比对）。"""
    return {
        (pd.Timestamp(d).strftime("%Y-%m-%d"), str(b))
        for d, b in zip(df["trade_date"], df["board"])
    }


@pytest.fixture
def mem_db(monkeypatch):
    """把 ``data.database.get_connection`` 换成一条**内存库**共享连接。

    ``_SharedConnection.close()`` 是 no-op ⇒ ``insert_*`` 内的 ``conn.close()`` 不会
    真关闭它，两次 insert 之间数据得以保留；生产库 ``DB_PATH`` 全程不被触碰。
    """
    raw = duckdb.connect(":memory:")
    shared = db._SharedConnection(raw)
    monkeypatch.setattr(db, "get_connection", lambda read_only=False: shared)
    yield shared
    raw.close()


# ─────────────────────── 1. 核心：两支列名逐字相等 ───────────────────────

def test_branches_have_identical_columns(monkeypatch):
    """🔴 核心契约锁：同一份数据的 DB 分支与 API 分支返回 ``list(df.columns)`` 逐字相等。

    覆盖**双路**（仓内铁律）：① 有 DB（新鲜）→ DB 分支；② 空 DB → API 分支。
    """
    canonical = list(nb._SUMMARY_COLUMNS)

    # —— 路 ①：有 DB 且新鲜 → DB 分支 ——
    monkeypatch.setattr("data.database.get_northbound_summary_db",
                        lambda: _db_phys_df(_DAY))
    monkeypatch.setattr("data.database.get_latest_trading_date", lambda: _DAY)
    db_out = nb.fetch_northbound_summary()
    assert list(db_out.columns) == canonical, "DB 分支未归一为规范中文列（_db_rows_to_summary 掉线？）"

    # —— 路 ②：空 DB → 走 API → API 分支 ——
    monkeypatch.setattr("data.database.get_northbound_summary_db",
                        lambda: pd.DataFrame())
    monkeypatch.setattr("data.database.get_latest_trading_date", lambda: _DAY)
    monkeypatch.setattr("akshare.stock_hsgt_fund_flow_summary_em", lambda: _ak_df(_DAY))
    monkeypatch.setattr("data.database.insert_northbound_summary", lambda df: len(df))
    api_out = nb.fetch_northbound_summary()
    assert list(api_out.columns) == canonical, "API 分支未归一为规范中文列"

    assert list(db_out.columns) == list(api_out.columns), "两支列名漂移（E6 之前的隐形杀手）"


# ─────────────────────── 2. 新鲜度判据（陈旧 → 让路 API） ───────────────────────

def test_stale_db_falls_back_to_api(monkeypatch):
    """DB 非空但 max 日期落后库内最新交易日 → **必须**走到 API 并落库。"""
    monkeypatch.setattr("data.database.get_northbound_summary_db",
                        lambda: _db_phys_df("2026-08-06"))
    monkeypatch.setattr("data.database.get_latest_trading_date", lambda: _DAY)

    calls = {"api": 0}
    written: list = []

    def fake_api():
        calls["api"] += 1
        return _ak_df(_DAY)

    monkeypatch.setattr("akshare.stock_hsgt_fund_flow_summary_em", fake_api)
    monkeypatch.setattr("data.database.insert_northbound_summary",
                        lambda df: written.append(df) or len(df))

    out = nb.fetch_northbound_summary()

    assert calls["api"] >= 1, "DB 陈旧时未走 API —— 「非空即 return」自锁陈旧回归"
    assert written, "API 拉到的汇总未写库"
    assert pd.Timestamp(out["交易日"].iloc[0]).strftime("%Y-%m-%d") == _DAY, (
        "返回值未采用 API 的最新数据"
    )


# ─────────────────────── 3. 新鲜时不得白耗网络 ───────────────────────

def test_fresh_db_skips_api(monkeypatch):
    """DB 已是最新 → 不调 API，直接返回 DB（且不写库）。"""
    monkeypatch.setattr("data.database.get_northbound_summary_db",
                        lambda: _db_phys_df(_DAY))
    monkeypatch.setattr("data.database.get_latest_trading_date", lambda: _DAY)

    def boom():
        raise AssertionError("DB 已最新却仍去拉 API（白耗网络）")

    monkeypatch.setattr("akshare.stock_hsgt_fund_flow_summary_em", boom)

    wrote = {"n": 0}
    monkeypatch.setattr("data.database.insert_northbound_summary",
                        lambda df: wrote.__setitem__("n", wrote["n"] + 1))

    out = nb.fetch_northbound_summary()

    assert wrote["n"] == 0, "DB 已最新却仍写库"
    assert list(out.columns) == list(nb._SUMMARY_COLUMNS)


# ─────────────────────── 4. 缺 PK 列 → 响亮失败且不损坏旧数据 ───────────────────────

def test_missing_board_raises(mem_db):
    """``insert_northbound_summary`` 缺 PK 列（``board``）→ ``ValueError``。

    并证「先删后写」是**事务原子**的：缺列失败**不得**把当天旧行删掉。
    """
    db.insert_northbound_summary(_db_phys_df())
    before = db.get_northbound_summary_db().shape[0]
    assert before == 4

    bad = _db_phys_df().drop(columns=["board"])
    with pytest.raises(ValueError):
        db.insert_northbound_summary(bad)

    after = db.get_northbound_summary_db().shape[0]
    assert after == before, "缺列写失败把当天旧行删了（DELETE 未随失败回滚）"


# ─────────────────────── 5. 缺非 PK 列 → 不许静默丢列 ───────────────────────

def test_missing_optional_col_is_not_silently_dropped():
    """``_summary_rows_for_db`` 缺**非 PK** 列 → 抛错（不是静默丢弃）。

    上游一改列名就少了 ``up_count``；若不显式断言，``_explicit_insert`` 会静默丢弃表外列
    ⇒ 「少写几列却照样成功」的同族静默丢列。
    """
    df = _ak_df().drop(columns=["上涨数"])
    with pytest.raises(ValueError):
        nb._summary_rows_for_db(df)


# ─────────────────────── 6. 完整替换 = 集合相等（铁律 12） ───────────────────────

def test_replace_is_set_equal(mem_db):
    """二次写 → ``(trade_date, board)`` **集合**不变；被挤出窗口的旧成员必须消失。"""
    df = _db_phys_df()
    db.insert_northbound_summary(df)
    s1 = _key_set(db.get_northbound_summary_db())

    # 幂等：同批再写一次，集合不变（比对集合而非行数）。
    db.insert_northbound_summary(df)
    s2 = _key_set(db.get_northbound_summary_db())
    assert s1 == s2, "二次写同一批后集合变了（重复行或丢行）"
    assert len(s1) == 4

    # 铁律 12：新批少了旧成员（板块改名）→ 旧成员必须被 DELETE 掉，不得残留。
    df2 = df.copy()
    df2.loc[df2["board"] == "港股通(深)", "board"] = "港股通(深)X"
    db.insert_northbound_summary(df2)
    s3 = _key_set(db.get_northbound_summary_db())
    assert s3 == _key_set(df2), "旧成员未被 DELETE，集合残留陈行（只 UPSERT 不删的回归）"
    assert "港股通(深)" not in {b for _, b in s3}


# ─────────────────────── 7. UI 契约锁：rename 键 ⊆ 规范列集 ───────────────────────

def _literal_rename_strict_keys(path: Path) -> set[str]:
    """AST 解析文件里 ``rename_strict(<df>, {字面量 dict}, ...)`` 的 **dict 字面量键**。"""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    keys: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Name) and func.id == "rename_strict"):
            continue
        if len(node.args) < 2 or not isinstance(node.args[1], ast.Dict):
            continue
        for k in node.args[1].keys:
            if isinstance(k, ast.Constant) and isinstance(k.value, str):
                keys.add(k.value)
    return keys


def test_ui_mapping_keys_subset_of_canonical():
    """``tab12`` Tab2 的 rename 键必须 ⊆ ``_SUMMARY_COLUMNS``（UI 与上游契约锁死）。"""
    keys = _literal_rename_strict_keys(_TAB12)
    assert keys, "未在 tab12 找到 rename_strict 的字面量映射 —— 守卫会空转（检查是否改走变量）"
    unknown = keys - set(nb._SUMMARY_COLUMNS)
    assert not unknown, f"UI rename 键漂移出规范列集（上游改列名而 UI 未跟上）：{sorted(unknown)}"


if __name__ == "__main__":       # pragma: no cover - 手动自检入口
    import subprocess
    raise SystemExit(subprocess.call([sys.executable, "-m", "pytest", __file__, "-q"]))
