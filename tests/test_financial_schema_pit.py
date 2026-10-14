"""财务表 PIT 披露日守卫（任务 ①-1）。

背景
----
`financial_data` 与 `stock_profitability` 记录财报「报告期」，但**没有**财报的
「实际披露日」。做 point-in-time（PIT）回测时，若用 report_period 近似，
会把「报告期结束前不该可见」的数据提前喂进模型（前视偏差）。本工单为两张表
各加一列 `announce_date VARCHAR(20)`（`YYYY-MM-DD`，未知为 NULL），并要求：

* **DDL 声明顺序 = 物理列顺序**：本仓对列序敏感（`_explicit_insert` 虽已按显式
  列名写入，但历史按位置 INSERT 的教训让「列序」成为被守护的不变式），
  故 `announce_date` 必须声明在 `updated_at` **之前**。
* **老库可迁移**：沿用 `xdxr_calibration` 的推荐姿势 —— `PRAGMA table_info`
  判断缺列 → `ALTER TABLE ... ADD COLUMN`（DuckDB 不支持 `ADD COLUMN IF NOT
  EXISTS`）。

本文件**绝不连生产库**：所有用例都用 `tmp_path` 下的临时库。
`_ensure_tables(conn)` 接受外部 conn，可直接注入。

🔴 证伪力
--------
把 `_ensure_tables` 中两段「PRAGMA 判断 → ALTER」注释掉后，
`test_legacy_*_migration_adds_announce_date` 必变红（老表补不上列）；
还原后变绿。已实测（见交付报告）。
"""
from __future__ import annotations

import sys
from pathlib import Path

import duckdb

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import data.database as dbmod  # noqa: E402

# ── DDL 声明顺序的真值（= 期望的物理列顺序，announce_date 在 updated_at 之前）──
_FIN_EXPECTED_COLS = [
    "symbol", "report_period", "roe", "roa", "gross_margin", "net_margin",
    "revenue_yoy", "profit_yoy", "debt_ratio", "eps", "bps", "current_ratio",
    "quick_ratio", "total_assets", "revenue", "net_profit",
    "announce_date", "updated_at",
]
_PROF_EXPECTED_COLS = [
    "symbol", "name", "roe", "net_profit_growth", "gross_margin", "net_margin",
    "revenue_growth", "eps", "bps", "report_date",
    "announce_date", "updated_at",
]

# ── 老库 DDL（无 announce_date），用于迁移用例 ──
_LEGACY_FIN_DDL = """
    CREATE TABLE financial_data (
        symbol          VARCHAR(10)  NOT NULL,
        report_period   VARCHAR(20)  NOT NULL,
        roe             DOUBLE,
        roa             DOUBLE,
        gross_margin    DOUBLE,
        net_margin      DOUBLE,
        revenue_yoy     DOUBLE,
        profit_yoy      DOUBLE,
        debt_ratio      DOUBLE,
        eps             DOUBLE,
        bps             DOUBLE,
        current_ratio   DOUBLE,
        quick_ratio     DOUBLE,
        total_assets    DOUBLE,
        revenue         DOUBLE,
        net_profit      DOUBLE,
        updated_at      TIMESTAMP    DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (symbol, report_period)
    )
"""
_LEGACY_PROF_DDL = """
    CREATE TABLE stock_profitability (
        symbol          VARCHAR(10)  PRIMARY KEY,
        name            VARCHAR(50),
        roe             DOUBLE,
        net_profit_growth DOUBLE,
        gross_margin    DOUBLE,
        net_margin      DOUBLE,
        revenue_growth  DOUBLE,
        eps             DOUBLE,
        bps             DOUBLE,
        report_date     VARCHAR(20),
        updated_at      TIMESTAMP    DEFAULT CURRENT_TIMESTAMP
    )
"""


def _cols(con, table: str) -> list[str]:
    """PRAGMA table_info 的物理列顺序（第 2 列是列名）。"""
    return [r[1] for r in con.execute(f"PRAGMA table_info('{table}')").fetchall()]


# ───────────────────────── 1. 建表：列存在 + 物理列序 ─────────────────────────

def test_financial_data_has_announce_date_in_ddl_order(tmp_path):
    """新建 financial_data：announce_date 存在，且物理列序 == DDL 声明顺序。"""
    con = duckdb.connect(str(tmp_path / "fresh.duckdb"))
    try:
        dbmod._ensure_tables(con)
        cols = _cols(con, "financial_data")
    finally:
        con.close()

    assert "announce_date" in cols, f"缺 announce_date 列：{cols}"
    assert cols == _FIN_EXPECTED_COLS, f"物理列序偏离 DDL：{cols}"
    # 判别性：announce_date 必须紧邻在 updated_at 之前（列序敏感性核心）
    assert cols[cols.index("announce_date") + 1] == "updated_at", (
        f"announce_date 必须紧邻 updated_at 之前：{cols}")


def test_stock_profitability_has_announce_date_in_ddl_order(tmp_path):
    """新建 stock_profitability：announce_date 存在，且物理列序 == DDL 声明顺序。"""
    con = duckdb.connect(str(tmp_path / "fresh.duckdb"))
    try:
        dbmod._ensure_tables(con)
        cols = _cols(con, "stock_profitability")
    finally:
        con.close()

    assert "announce_date" in cols, f"缺 announce_date 列：{cols}"
    assert cols == _PROF_EXPECTED_COLS, f"物理列序偏离 DDL：{cols}"
    assert cols[cols.index("announce_date") + 1] == "updated_at", (
        f"announce_date 必须紧邻 updated_at 之前：{cols}")


# ───────────────────────── 2. 迁移：老库补列且不丢数据 ─────────────────────────

def test_legacy_financial_data_migration_adds_announce_date(tmp_path):
    """老 financial_data（无列）已有 1 行 → _ensure_tables 补列、旧数据不丢。"""
    con = duckdb.connect(str(tmp_path / "legacy.duckdb"))
    try:
        con.execute(_LEGACY_FIN_DDL)
        con.execute(
            "INSERT INTO financial_data (symbol, report_period, roe) "
            "VALUES ('600000', '2025-12-31', 12.3)")
        # 迁移前确实没有该列（判别性：否则本用例对本工单无意义）
        assert "announce_date" not in _cols(con, "financial_data")

        dbmod._ensure_tables(con)

        cols = _cols(con, "financial_data")
        assert "announce_date" in cols, f"迁移后仍缺 announce_date：{cols}"
        row = con.execute(
            "SELECT symbol, report_period, roe, announce_date "
            "FROM financial_data").fetchall()
    finally:
        con.close()

    assert row == [("600000", "2025-12-31", 12.3, None)], (
        f"旧行须原样保留、新列为 NULL，实际：{row}")


def test_legacy_stock_profitability_migration_adds_announce_date(tmp_path):
    """老 stock_profitability（无列）已有 1 行 → _ensure_tables 补列、旧数据不丢。"""
    con = duckdb.connect(str(tmp_path / "legacy.duckdb"))
    try:
        con.execute(_LEGACY_PROF_DDL)
        con.execute(
            "INSERT INTO stock_profitability (symbol, name, roe) "
            "VALUES ('000001', '平安银行', 9.8)")
        assert "announce_date" not in _cols(con, "stock_profitability")

        dbmod._ensure_tables(con)

        cols = _cols(con, "stock_profitability")
        assert "announce_date" in cols, f"迁移后仍缺 announce_date：{cols}"
        row = con.execute(
            "SELECT symbol, name, roe, announce_date "
            "FROM stock_profitability").fetchall()
    finally:
        con.close()

    assert row == [("000001", "平安银行", 9.8, None)], (
        f"旧行须原样保留、新列为 NULL，实际：{row}")


def test_ensure_tables_is_idempotent_on_migrated_db(tmp_path):
    """迁移后重复调用 _ensure_tables 不得报错（ALTER 只在缺列时执行）。"""
    con = duckdb.connect(str(tmp_path / "idem.duckdb"))
    try:
        con.execute(_LEGACY_FIN_DDL)
        con.execute(_LEGACY_PROF_DDL)
        dbmod._ensure_tables(con)
        dbmod._ensure_tables(con)     # 第二次：列已存在，跳过 ALTER
        assert "announce_date" in _cols(con, "financial_data")
        assert "announce_date" in _cols(con, "stock_profitability")
    finally:
        con.close()


# ───────────────────────── 3. 写入链路：df 上的新列自动落库 ─────────────────────────

def test_financial_col_map_declares_announce_date():
    """列名白名单必须含 announce_date 映射（否则上游列名被静默丢弃）。"""
    assert dbmod._FINANCIAL_COL_MAP.get("announce_date") == "announce_date"


def test_explicit_insert_persists_announce_date(tmp_path):
    """_explicit_insert 按 df∩表列写入 → 新列随 df 自动带上并落库。

    不调用 insert_financial_data（那条路径经 get_connection 打开生产库）。
    """
    import pandas as pd

    con = duckdb.connect(str(tmp_path / "write.duckdb"))
    try:
        dbmod._ensure_tables(con)
        df = pd.DataFrame([{
            "symbol": "600000",
            "report_period": "2026-06-30",
            "announce_date": "2026-08-20",
        }])
        n = dbmod._explicit_insert(
            con, "financial_data", df, ("symbol", "report_period"))
        got = con.execute(
            "SELECT symbol, report_period, announce_date "
            "FROM financial_data").fetchall()
    finally:
        con.close()

    assert n == 1
    assert got == [("600000", "2026-06-30", "2026-08-20")], got
