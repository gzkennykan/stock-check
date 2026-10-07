"""B2 守卫：``tools/check_data_freshness.py::find_off_calendar_dates`` 只读哨兵测试。

用**临时 DuckDB 文件**构造「脏库（含非交易日行）」「干净库」「缺表」「空日历」四种情形，
**绝不触碰生产库**。承重点是：脏库必须报出非法日期，干净库必须报空。

🔴 证伪力映射
* 让 ``find_off_calendar_dates`` 恒返回 ``[]``（退回「看不见脏数据」）
    → ``test_reports_off_calendar_dates``、``test_inspect_db_surfaces_off_calendar`` 变红。
* 让它恒返回全部日期（误报）
    → ``test_clean_db_reports_nothing`` 变红。
* ``inspect_db`` 不再把命中并入返回结构 / 退出码
    → ``test_inspect_db_surfaces_off_calendar`` 变红。
"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import duckdb

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import tools.check_data_freshness as fresh     # noqa: E402


def _mk_db(path, trading_days, table_dates, table="fund_flow_daily"):
    """建临时库：daily_kline=交易日历；table=待检表（table_dates 为 (日期, 行数)）。"""
    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE daily_kline (symbol VARCHAR, trade_date DATE)")
    for d in trading_days:
        con.execute("INSERT INTO daily_kline VALUES ('000001', ?)", [d])
    con.execute(f"CREATE TABLE {table} (symbol VARCHAR, trade_date DATE, v INT)")
    for d, n in table_dates:
        for i in range(n):
            con.execute(f"INSERT INTO {table} VALUES (?, ?, 1)", [f"s{i}", d])
    return con


def test_reports_off_calendar_dates(tmp_path):
    """脏库：2026-09-27 不在日历内 → 报出 (日期, 行数)。"""
    con = _mk_db(tmp_path / "dirty.duckdb",
                 ["2026-09-28", "2026-09-30"],
                 [("2026-09-30", 2), ("2026-09-27", 3)])
    try:
        assert fresh.find_off_calendar_dates(con) == [(date(2026, 9, 27), 3)]
    finally:
        con.close()


def test_clean_db_reports_nothing(tmp_path):
    """干净库：所有行都在日历内 → 空。"""
    con = _mk_db(tmp_path / "clean.duckdb",
                 ["2026-09-28", "2026-09-30"],
                 [("2026-09-28", 1), ("2026-09-30", 4)])
    try:
        assert fresh.find_off_calendar_dates(con) == []
    finally:
        con.close()


def test_missing_table_reports_nothing(tmp_path):
    """待检表不存在 → 空（按「无脏数据」处理，不误报）。"""
    con = _mk_db(tmp_path / "notable.duckdb", ["2026-09-30"], [])
    try:
        assert fresh.find_off_calendar_dates(con, table="no_such_table") == []
    finally:
        con.close()


def test_empty_calendar_reports_nothing(tmp_path):
    """交易日历为空 → 空（无基准可判，宁可不报也不误杀全部日期）。"""
    con = _mk_db(tmp_path / "emptycal.duckdb", [], [("2026-09-27", 5)])
    try:
        assert fresh.find_off_calendar_dates(con) == []
    finally:
        con.close()


def test_inspect_db_surfaces_off_calendar(tmp_path):
    """集成：``inspect_db`` 必须把命中并入返回结构，并抬升退出码到 EXIT_STALE。"""
    path = tmp_path / "inspect.duckdb"
    con = _mk_db(path, ["2026-09-28", "2026-09-30"],
                 [("2026-09-30", 2), ("2026-09-27", 3)])
    con.close()                                     # 关闭写连接，供只读巡检打开

    report = fresh.inspect_db(path)
    assert report["summary"]["n_off_calendar"] == 1
    assert report["off_calendar"] == [{"date": "2026-09-27", "rows": 3}]
    assert report["exit_code"] == fresh.EXIT_STALE
