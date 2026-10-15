"""``industry_spot`` 的行业快照时间维度守卫（2026-10-15）。

背景
----
旧表主键只有 ``name`` ⇒ 同行业的新快照会**覆盖**旧快照（``snapshot_date`` 也落在
``DO UPDATE SET`` 里被改写），整表永远只有一天的数据 ⇒ **行业快照没有历史**。
现改为主键 ``(name, snapshot_date)`` 并逐日留档；旧库由 ``_migrate_industry_spot_pk``
原地升级（DuckDB 不支持 ``ALTER TABLE ... ADD PRIMARY KEY``，故走 rename→create→copy→drop）。

本文件在 ``tmp_path`` 迷你库上验证：**绝不碰生产库**（monkeypatch ``get_connection``）。

🔴 证伪力映射（把实现改回/改坏，对应断言必变红）
------------------------------------------------
* 把 ``insert_industry_spot`` 的冲突键改回单列 ``("name",)``（且表仍是单列主键）
    → ``test_snapshots_accumulate_by_date`` 变红（只剩 1 天）。
* 删掉 ``_ensure_tables`` 里对 ``_migrate_industry_spot_pk`` 的调用
    → ``test_migration_upgrades_old_pk`` 变红（PK 仍为 ``['name']``）。
* 迁移改成「不搬运数据」（去掉 INSERT ... SELECT）
    → ``test_migration_upgrades_old_pk`` 的 3 行断言变红。
* 迁移做成非幂等（每次重建）
    → ``test_migration_is_idempotent`` 变红（数据被反复搬空）。
* ``_upsert_by_key`` 不再「只覆盖本次 df 提供的列」
    → ``test_two_sources_complement_on_same_key`` 变红。
"""
from __future__ import annotations

import sys
from pathlib import Path

import duckdb
import pandas as pd
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import data.database as dbmod  # noqa: E402

# 旧版 DDL（主键只有 name）——用于构造「待迁移」的库
_OLD_DDL = """
    CREATE TABLE IF NOT EXISTS industry_spot (
        name            VARCHAR(50)  PRIMARY KEY,
        pct_change      DOUBLE,
        fund_flow       DOUBLE,
        turnover        DOUBLE,
        up_count        INTEGER,
        down_count      INTEGER,
        snapshot_date   DATE         NOT NULL,
        updated_at      TIMESTAMP    DEFAULT CURRENT_TIMESTAMP
    )
"""


@pytest.fixture
def mini(tmp_path, monkeypatch):
    """迷你库 + 把 get_connection 指向它（每次调用新连接）。"""
    db_path = tmp_path / "spot.duckdb"
    monkeypatch.setattr(
        dbmod, "get_connection",
        lambda read_only=False: duckdb.connect(str(db_path)))
    return db_path


def _pk_cols(db_path) -> list[str] | None:
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        r = con.execute(
            "SELECT constraint_column_names FROM duckdb_constraints() "
            "WHERE table_name = 'industry_spot' AND constraint_type = 'PRIMARY KEY'"
        ).fetchall()
        return list(r[0][0]) if r else None
    finally:
        con.close()


def _rows(db_path):
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        return con.execute(
            "SELECT name, snapshot_date, pct_change FROM industry_spot "
            "ORDER BY snapshot_date, name").fetchall()
    finally:
        con.close()


def _df(names, pct, **extra) -> pd.DataFrame:
    d = {"name": list(names), "pct_change": list(pct)}
    d.update({k: list(v) for k, v in extra.items()})
    return pd.DataFrame(d)


def test_snapshots_accumulate_by_date(mini):
    """同行业两个交易日各写一次 → 必须各自留档（4 行），而不是互相覆盖（2 行）。"""
    dbmod.insert_industry_spot(_df(["半导体", "白酒"], [1.5, -0.5]),
                               "2026-10-14")
    dbmod.insert_industry_spot(_df(["半导体", "白酒"], [2.5, -0.9]),
                               "2026-10-15")

    rows = _rows(mini)
    assert len(rows) == 4, f"两个交易日应各留 2 行，实际 {len(rows)} 行：{rows}"
    dates = sorted({str(r[1]) for r in rows})
    assert dates == ["2026-10-14", "2026-10-15"], f"两天的快照都应存在：{dates}"


def test_get_returns_latest_by_default_and_by_date(mini):
    """默认读最新快照；显式传日期则读那天。"""
    dbmod.insert_industry_spot(_df(["半导体"], [1.5]), "2026-10-14")
    dbmod.insert_industry_spot(_df(["半导体"], [2.5]), "2026-10-15")

    latest = dbmod.get_industry_spot()
    assert len(latest) == 1, f"默认应只返回最新一天：{latest}"
    assert float(latest["pct_change"].iloc[0]) == 2.5

    old = dbmod.get_industry_spot("2026-10-14")
    assert len(old) == 1, f"按日期应能取到历史快照：{old}"
    assert float(old["pct_change"].iloc[0]) == 1.5

    assert dbmod.get_industry_spot_latest_date() == "2026-10-15"


def test_migration_upgrades_old_pk(mini):
    """旧库（主键只有 name）经 _ensure_tables 后必须升为复合主键，且旧数据无损。"""
    con = duckdb.connect(str(mini))
    con.execute(_OLD_DDL)
    con.execute("INSERT INTO industry_spot (name, pct_change, snapshot_date) VALUES "
                "('半导体', 1.5, DATE '2026-10-14'), ('白酒', -0.5, DATE '2026-10-14')")
    con.close()
    assert _pk_cols(mini) == ["name"], "前置：构造的应是旧主键"

    # 真实路径：insert_industry_spot 内部会先 _ensure_tables
    dbmod.insert_industry_spot(_df(["半导体"], [2.5]), "2026-10-15")

    assert _pk_cols(mini) == ["name", "snapshot_date"], \
        f"旧主键应被迁移为 (name, snapshot_date)：{_pk_cols(mini)}"
    rows = _rows(mini)
    assert len(rows) == 3, f"旧数据必须无损搬运（2 旧 + 1 新），实际 {len(rows)} 行：{rows}"


def test_migration_is_idempotent(mini):
    """已是复合主键时反复调 _ensure_tables 不得动车、不得丢数据。"""
    dbmod.insert_industry_spot(_df(["半导体"], [1.5]), "2026-10-14")
    for _ in range(3):
        dbmod._ensure_tables(duckdb.connect(str(mini)))

    assert _pk_cols(mini) == ["name", "snapshot_date"]
    rows = _rows(mini)
    assert len(rows) == 1, f"幂等调用后数据不应变化，实际 {len(rows)} 行"
    assert str(rows[0][1]) == "2026-10-14"


def test_two_sources_complement_on_same_key(mini):
    """回归：同一 (name, snapshot_date) 的两个上游源互补，后写者不得清空先写者独有列。"""
    dbmod.insert_industry_spot(
        pd.DataFrame({"name": ["半导体"], "pct_change": [1.5],
                      "turnover": [1e9], "up_count": [30], "down_count": [10]}),
        "2026-10-14")
    dbmod.insert_industry_spot(
        pd.DataFrame({"name": ["半导体"], "pct_change": [1.6], "fund_flow": [2e8]}),
        "2026-10-14")

    con = duckdb.connect(str(mini), read_only=True)
    try:
        r = con.execute(
            "SELECT turnover, up_count, fund_flow FROM industry_spot").fetchall()
    finally:
        con.close()
    assert len(r) == 1, f"同一键不应产生第二行：{r}"
    turnover, up_count, fund_flow = r[0]
    assert turnover == 1e9 and up_count == 30, f"第二个源不得清空第一个源的列：{r}"
    assert fund_flow == 2e8, f"第二个源应补上 fund_flow：{r}"


def test_upsert_builder_rejects_unknown_conflict_col():
    """冲突列若不在写入列内，必须**报错**而不是静默生成坏 SQL。"""
    con = duckdb.connect(":memory:")
    try:
        con.execute("CREATE TABLE t (a INTEGER, b INTEGER, PRIMARY KEY (a))")
        with pytest.raises(ValueError, match="冲突列"):
            dbmod._upsert_by_key(con, "t", pd.DataFrame({"a": [1]}),
                                 ("a",), conflict_cols=("a", "b"))
    finally:
        con.close()
