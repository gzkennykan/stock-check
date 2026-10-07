"""守卫(d) 只读哨兵：``tools/check_data_freshness.py::find_stale_snapshot_days`` 测试。

用**临时 DuckDB 文件**构造「含整日陈旧副本的库」「干净库」「缺表」「证据不足」四种情形，
**绝不触碰生产库**。承重点是：脏库必须报出陈旧日，干净库必须报空。

🔴 证伪力映射
* 让 ``find_stale_snapshot_days`` 恒返回 ``[]``（退回「看不见陈旧」）
    → ``test_reports_stale_day``、``test_inspect_db_surfaces_stale_snapshot`` 变红。
* 让它恒返回全部相邻日对（误报）
    → ``test_clean_db_reports_nothing`` 变红。
* 丢掉最小可比数过滤
    → ``test_below_min_comparable_reports_nothing`` 变红。
* ``inspect_db`` 不再把命中并入返回结构 / 退出码
    → ``test_inspect_db_surfaces_stale_snapshot`` 变红。
"""
from __future__ import annotations

import sys
from pathlib import Path

import duckdb

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import tools.check_data_freshness as fresh  # noqa: E402


_FF_COLS = ("price", "pct_change", "turnover_rate",
            "capital_inflow", "capital_outflow", "main_net", "turnover")


def _mk_db(path, days, n_symbols, *, make_stale_last=False, calendar=None):
    """建临时库：``daily_kline`` = 交易日历；``fund_flow_daily`` 由本表日期定义相邻。

    :param days: ``fund_flow_daily`` 的日期序列（升序）。
    :param n_symbols: 每日写入的股票数（symbol 相同跨日，保证可配对）。
    :param make_stale_last: 为真时令**最后一日**的 7 个字段整日等于前一日（构造陈旧副本）。
    :param calendar: ``daily_kline`` 的日期（默认与 ``days`` 同）；供 ``inspect_db`` 用。
    """
    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE daily_kline (symbol VARCHAR, trade_date DATE)")
    for d in (calendar if calendar is not None else days):
        con.execute("INSERT INTO daily_kline VALUES ('000001', ?)", [d])

    col_defs = ", ".join(f"{c} DOUBLE" for c in _FF_COLS)
    con.execute(
        f"CREATE TABLE fund_flow_daily (symbol VARCHAR, trade_date DATE, {col_defs})")

    prev_vals = None
    for idx, d in enumerate(days):
        is_last = idx == len(days) - 1
        if make_stale_last and is_last and prev_vals is not None:
            vals = prev_vals                      # 整日原样重复前一日 → 陈旧副本
        else:
            vals = [float(idx + 1)] * len(_FF_COLS)   # 每日一个互不相同的新值 → 非陈旧
        placeholders = ", ".join(["?"] * len(_FF_COLS))
        for i in range(n_symbols):
            con.execute(
                f"INSERT INTO fund_flow_daily VALUES (?, ?, {placeholders})",
                [f"s{i:04d}", d] + list(vals))
        prev_vals = vals
    return con


def test_reports_stale_day(tmp_path):
    """脏库：末日整日重复前一日（120 只 ≥ 100）→ 报出恰好一条，frac=1.0。"""
    con = _mk_db(tmp_path / "stale.duckdb",
                 ["2026-09-29", "2026-09-30"], 120, make_stale_last=True)
    try:
        res = fresh.find_stale_snapshot_days(con)
        assert len(res) == 1
        assert res[0]["date"] == "2026-09-30"
        assert res[0]["prev"] == "2026-09-29"
        assert res[0]["compared"] == 120
        assert res[0]["identical"] == 120
        assert res[0]["frac"] == 1.0
    finally:
        con.close()


def test_clean_db_reports_nothing(tmp_path):
    """干净库：相邻日数据不同 → 空。"""
    con = _mk_db(tmp_path / "clean.duckdb",
                 ["2026-09-29", "2026-09-30"], 120)
    try:
        assert fresh.find_stale_snapshot_days(con) == []
    finally:
        con.close()


def test_missing_table_reports_nothing(tmp_path):
    """待检表不存在 → 空（按「无陈旧副本」处理，不误报、不抛异常）。"""
    con = duckdb.connect(str(tmp_path / "notable.duckdb"))
    try:
        assert fresh.find_stale_snapshot_days(con, table="no_such_table") == []
    finally:
        con.close()


def test_below_min_comparable_reports_nothing(tmp_path):
    """共同个股 < STALE_MIN_COMPARABLE → 证据不足，空。"""
    con = _mk_db(tmp_path / "small.duckdb",
                 ["2026-09-29", "2026-09-30"], 3, make_stale_last=True)
    try:
        assert fresh.find_stale_snapshot_days(con) == []
    finally:
        con.close()


def test_inspect_db_surfaces_stale_snapshot(tmp_path):
    """集成：``inspect_db`` 必须把命中并入返回结构，并抬升退出码到 EXIT_STALE。"""
    path = tmp_path / "inspect.duckdb"
    con = _mk_db(path, ["2026-09-29", "2026-09-30"], 120, make_stale_last=True)
    con.close()                                     # 关闭写连接，供只读巡检打开

    report = fresh.inspect_db(path)
    assert report["summary"]["n_stale_snapshot"] == 1
    assert len(report["stale_snapshot"]) == 1
    assert report["stale_snapshot"][0]["date"] == "2026-09-30"
    assert report["stale_snapshot"][0]["prev"] == "2026-09-29"
    assert report["exit_code"] == fresh.EXIT_STALE


if __name__ == "__main__":       # pragma: no cover - 手动自检入口
    import subprocess
    raise SystemExit(subprocess.call([sys.executable, "-m", "pytest", __file__, "-q"]))
