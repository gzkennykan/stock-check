"""守卫：``insert_zt_pool`` 的归属日必须落在 ``daily_kline`` 交易日历内。

背景（生产库实测）：``data/zt_pool.py:21-22`` 用 wall-clock ``_today_str()`` 决定归属日，
写入端原本**没有**交易日历守卫 ⇒ 2026-10-07（国庆假期，不在日历内）被当成交易日
写入 **52 行**脏数据（``pool_type='zt'``）。同族先例是资金流的守卫(a)
``_ensure_trade_dates_are_trading_days``（本文件复用它）。

全部用例使用**临时 DuckDB 文件**并通过 monkeypatch 替换 ``data.database.get_connection``，
**绝不触碰生产库**。

🔴 证伪力映射（把实现改坏，下列断言必变红）
------------------------------------------------
* 删掉 ``insert_zt_pool`` 里的 ``_ensure_trade_dates_are_trading_days`` 调用
    → ``test_rejects_non_trading_day``、``test_guard_runs_before_delete`` 变红。
* 把守卫挪到 ``DELETE`` **之后**
    → ``test_guard_runs_before_delete`` 变红（旧行已被误删）。
* 改回「日历表缺失 / 查不到就放行」的宽容分支
    → ``test_rejects_non_trading_day``、``test_missing_calendar_raises`` 变红。
* 过度拦截（连真交易日也写不进）
    → ``test_accepts_real_trading_day`` 变红。
* 调用方不再降级（异常逃逸到 UI / 内嵌调度）
    → ``test_caller_degrades_to_warning`` 变红。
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
import data.zt_pool as zt       # noqa: E402

# 生产库里被污染的那一天（国庆假期，不在 daily_kline 日历内）
_OFF_CALENDAR = "2026-10-07"
_TRADING_DAY = "2026-10-09"


class _NoCloseConn:
    """包一层，使被测函数的 ``conn.close()`` 变 no-op，从而复用同一临时库连接。"""

    def __init__(self, con):
        self._con = con

    def __getattr__(self, name):
        return getattr(self._con, name)

    def close(self):        # noqa: D401 - 故意不关闭底层连接
        pass


@pytest.fixture()
def temp_zt_db(tmp_path, monkeypatch):
    con = duckdb.connect(str(tmp_path / "zt_guard.duckdb"))
    db._ensure_tables(con)                     # 建出 daily_kline / zt_pool_daily 等
    # 注意：调用方有 read_only=True 的读路径，故用 *a/**k 兜住关键字参数。
    monkeypatch.setattr(db, "get_connection", lambda *a, **k: _NoCloseConn(con))
    yield con
    con.close()


def _zt_df(codes=("000011",)):
    return pd.DataFrame({"code": list(codes), "price": [10.0] * len(codes)})


def _seed_trading_day(con, day=_TRADING_DAY):
    con.execute(
        "INSERT INTO daily_kline (symbol, trade_date, close) VALUES ('000001', ?, 1.0)",
        [day])


def test_rejects_non_trading_day(temp_zt_db):
    """归属日落在非交易日 → ValueError 且**点名该日期**，一行都不写。"""
    con = temp_zt_db
    _seed_trading_day(con)
    with pytest.raises(ValueError) as ei:
        db.insert_zt_pool(_zt_df(), trade_date=_OFF_CALENDAR, pool_type="zt")
    msg = str(ei.value)
    assert _OFF_CALENDAR in msg
    assert "非交易日" in msg or "daily_kline" in msg
    # 主语已参数化：报错应说「涨停板池归属日」，而不是资金流那句
    assert "涨停板池归属日" in msg
    assert con.execute("SELECT COUNT(*) FROM zt_pool_daily").fetchone()[0] == 0


def test_guard_runs_before_delete(temp_zt_db):
    """🔴 守卫必须在 ``DELETE`` **之前**：同日已存在的行不得被「先删后拒」清掉。"""
    con = temp_zt_db
    _seed_trading_day(con)
    # 直插一行，模拟历史遗留的同日脏数据（绕过守卫）
    con.execute(
        "INSERT INTO zt_pool_daily (symbol, trade_date, pool_type, name) "
        "VALUES ('000011', DATE '2026-10-07', 'zt', '深物业A')")
    assert con.execute("SELECT COUNT(*) FROM zt_pool_daily").fetchone()[0] == 1

    with pytest.raises(ValueError):
        db.insert_zt_pool(_zt_df(), trade_date=_OFF_CALENDAR, pool_type="zt")

    assert con.execute("SELECT COUNT(*) FROM zt_pool_daily").fetchone()[0] == 1, \
        "守卫在 DELETE 之后执行 → 旧行被误删（本行即为该顺序的证伪点）"


def test_accepts_real_trading_day(temp_zt_db):
    """防回退：合法交易日必须仍能写入，且保持「先删同 (date, pool_type) 再插」语义。"""
    con = temp_zt_db
    _seed_trading_day(con)
    assert db.insert_zt_pool(_zt_df(["000011", "000012"]),
                             trade_date=_TRADING_DAY, pool_type="zt") == 2
    assert db.insert_zt_pool(_zt_df(["000011"]),
                             trade_date=_TRADING_DAY, pool_type="zt") == 1
    got = con.execute(
        "SELECT COUNT(*) FROM zt_pool_daily WHERE trade_date = CAST(? AS DATE)",
        [_TRADING_DAY]
    ).fetchone()[0]
    assert got == 1, "第二次写入前应已删掉同 (date, pool_type) 的旧行"


def test_other_pool_type_not_deleted(temp_zt_db):
    """DELETE 只限本 ``pool_type``，同日其它池不受影响。"""
    con = temp_zt_db
    _seed_trading_day(con)
    db.insert_zt_pool(_zt_df(["000011"]), trade_date=_TRADING_DAY, pool_type="strong")
    db.insert_zt_pool(_zt_df(["000012"]), trade_date=_TRADING_DAY, pool_type="zt")
    assert con.execute("SELECT COUNT(*) FROM zt_pool_daily").fetchone()[0] == 2


def test_missing_calendar_raises(temp_zt_db, monkeypatch):
    """响度要求：``daily_kline`` 表不存在 → 也 raise（配置错误不得静默放行）。"""
    con = temp_zt_db
    con.execute("DROP TABLE daily_kline")
    monkeypatch.setattr(db, "_ensure_tables", lambda _c: None)   # 阻止自动重建
    with pytest.raises(ValueError) as ei:
        db.insert_zt_pool(_zt_df(), trade_date=_TRADING_DAY, pool_type="zt")
    msg = str(ei.value)
    assert "daily_kline" in msg and "不存在" in msg


def test_caller_degrades_to_warning(temp_zt_db, monkeypatch):
    """调用方承重：``get_zt_pool`` 把写入异常吞成 warning 并**照常返回上游 df**
    （UI 仍看得到当日涨停，只是不落库）—— 这是「非交易日不炸 UI / 不炸同步链路」的关键。"""
    con = temp_zt_db
    _seed_trading_day(con)
    monkeypatch.setattr(zt, "_fetch_zt_pool", lambda date=None: _zt_df(["000011"]))

    out = zt.get_zt_pool(date=_OFF_CALENDAR, force_refresh=True)   # 不得抛异常

    assert len(out) == 1, "上游数据应原样返回（降级而非失败）"
    assert con.execute("SELECT COUNT(*) FROM zt_pool_daily").fetchone()[0] == 0, \
        "非交易日归属日不得落库"
