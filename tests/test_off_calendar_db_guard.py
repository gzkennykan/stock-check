"""B1 守卫：``insert_fund_flow_snapshot`` 归属日必须落在 ``daily_kline`` 交易日历内。

全部用例使用**临时 DuckDB 文件**并通过 monkeypatch 替换 ``data.database.get_connection``，
**绝不触碰生产库**。

🔴 证伪力映射（把实现改坏，下列断言必变红）
------------------------------------------------
* 删掉 ``_ensure_trade_dates_are_trading_days`` 调用（退回「什么都写」）
    → ``test_rejects_non_trading_day``、``test_mixed_dates_rejects_whole_batch``、
      ``test_sync_reports_error_on_off_calendar_date`` 变红。
* 改回「日历表缺失 / 查不到就放行」的宽容分支
    → ``test_rejects_non_trading_day``、``test_missing_calendar_raises`` 变红。
* 过度拦截（连真交易日也写不进）
    → ``test_accepts_real_trading_day`` 变红。
* 写入异常不再被上层 ``sync_fund_flow_snapshot`` 转成 ``status="error"``（异常逃逸）
    → ``test_sync_reports_error_on_off_calendar_date`` 变红。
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

import data.database as db      # noqa: E402
import data.fund_flow as ff     # noqa: E402


class _NoCloseConn:
    """包一层，使被测函数的 ``conn.close()`` 变 no-op，从而复用同一临时库连接。"""

    def __init__(self, con):
        self._con = con

    def __getattr__(self, name):
        return getattr(self._con, name)

    def close(self):        # noqa: D401 - 故意不关闭底层连接
        pass


@pytest.fixture()
def temp_db(tmp_path, monkeypatch):
    con = duckdb.connect(str(tmp_path / "guard.duckdb"))
    db._ensure_tables(con)                     # 建出 daily_kline / fund_flow_daily 等
    monkeypatch.setattr(db, "get_connection", lambda: _NoCloseConn(con))
    yield con
    con.close()


def _snapshot_df(codes=("000001",)):
    return pd.DataFrame({"code": list(codes), "price": [10.0] * len(codes)})


def _seed_trading_day(con, day="2026-09-30"):
    con.execute(
        "INSERT INTO daily_kline (symbol, trade_date, close) VALUES ('000001', ?, 1.0)",
        [day])


def test_rejects_non_trading_day(temp_db):
    """归属日落在非交易日（周日）→ 抛 ValueError 且点名该日期，且一行都不写。"""
    con = temp_db
    _seed_trading_day(con, "2026-09-30")
    with pytest.raises(ValueError) as ei:
        db.insert_fund_flow_snapshot(_snapshot_df(), trade_date="2026-09-27")
    msg = str(ei.value)
    assert "2026-09-27" in msg
    assert "非交易日" in msg or "daily_kline" in msg
    assert con.execute("SELECT COUNT(*) FROM fund_flow_daily").fetchone()[0] == 0


def test_accepts_real_trading_day(temp_db):
    """防回退：合法交易日必须仍能正常写入。"""
    con = temp_db
    _seed_trading_day(con, "2026-09-30")
    n = db.insert_fund_flow_snapshot(_snapshot_df(), trade_date="2026-09-30")
    assert n == 1
    got = con.execute(
        "SELECT COUNT(*) FROM fund_flow_daily WHERE trade_date = DATE '2026-09-30'"
    ).fetchone()[0]
    assert got == 1


def test_missing_calendar_raises(temp_db, monkeypatch):
    """响度要求：daily_kline 表不存在 → 也 raise（配置错误不得静默放行）。"""
    con = temp_db
    con.execute("DROP TABLE daily_kline")
    monkeypatch.setattr(db, "_ensure_tables", lambda _c: None)   # 阻止自动重建
    with pytest.raises(ValueError) as ei:
        db.insert_fund_flow_snapshot(_snapshot_df(), trade_date="2026-09-30")
    msg = str(ei.value)
    assert "daily_kline" in msg and "不存在" in msg


def test_mixed_dates_rejects_whole_batch(temp_db):
    """一批里只要有一条非交易日 → 整批拒绝（点名非法日期），合法那条也不落库。"""
    con = temp_db
    _seed_trading_day(con, "2026-09-30")
    df = pd.DataFrame({
        "code": ["000001", "000002"],
        "trade_date": ["2026-09-30", "2026-09-19"],     # 9/19 是周六
        "price": [1.0, 2.0],
    })
    with pytest.raises(ValueError) as ei:
        db.insert_fund_flow_snapshot(df)
    assert "2026-09-19" in str(ei.value)
    assert con.execute("SELECT COUNT(*) FROM fund_flow_daily").fetchone()[0] == 0


def test_sync_reports_error_on_off_calendar_date(temp_db, monkeypatch):
    """上层承重：写入被守卫拦截时，``sync_fund_flow_snapshot`` 必须返回 status="error"
    （异常被 ``data/fund_flow.py`` 的写入 except 捕获），而不是未捕获异常炸掉调用链。
    即便走 force 逃生口也一样被拦。"""
    con = temp_db
    _seed_trading_day(con, "2026-09-30")
    monkeypatch.setattr(ff, "get_latest_trading_date", lambda: "2026-09-27")  # 非日历内
    monkeypatch.setattr(ff, "get_fund_flow_latest_date", lambda: None)
    monkeypatch.setattr(ff, "_fetch_daily_ranking_from_10jqka", lambda: _snapshot_df())

    result = ff.sync_fund_flow_snapshot(force=True)

    assert result["status"] == "error"
    assert result["count"] == 0
    assert "写入DB失败" in result["message"]
    assert "2026-09-27" in result["message"]
    assert con.execute("SELECT COUNT(*) FROM fund_flow_daily").fetchone()[0] == 0
