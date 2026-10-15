# -*- coding: utf-8 -*-
"""守卫：``load_book`` 的 ``exclude_st`` 与 ``exclude_retire`` 必须是**两个独立开关**。

🔴 证伪力映射（改坏了哪个会红）
------------------------------------------------
| 变异 | 结果 |
|---|---|
| 把 ``exclude_retire`` 参数删掉 / 不生效 | ``test_include_st_keeps_out_retire`` 红 |
| 把两个条件用 ``or`` 合并回「一条掩码」（即旧的 `~(ST or 退)` 写法） | ``test_include_st_keeps_out_retire`` 红（ST 臂会连带放回「退」） |
| 把 ``exclude_st`` 也换成 `and` / 恒 False | ``test_default_excludes_both`` 红 |
| 把 ``names`` 从第 4 个位置参数挪走 | ``test_positional_caller_compat`` 红 |

背景（2026-10-15 用户裁定）：**ST / *ST 可进入计算范围**；
但**名字含「退」的退市整理期股**与**已摘牌股**一律不理会。
修复前 `daily_data.py` 把二者合并成一条掩码，导致「想放回 ST 就必然连带放回退市股」。
"""
from __future__ import annotations

import datetime as dt

import duckdb
import pytest

from backtest.daily_data import load_book

_MIN_DAYS = 10
_N_BARS = 15


def _make_con() -> duckdb.DuckDBPyConnection:
    """造一个内存库：5 只票，各 15 根日线（>= _MIN_DAYS）。"""
    con = duckdb.connect(":memory:")
    con.execute(
        "CREATE TABLE daily_kline (symbol VARCHAR, trade_date DATE, open DOUBLE, "
        "high DOUBLE, low DOUBLE, close DOUBLE, volume DOUBLE)"
    )
    con.execute("CREATE TABLE adjust_factor (symbol VARCHAR, trade_date DATE, factor DOUBLE)")
    base = dt.date(2026, 1, 5)
    rows = []
    for i, sym in enumerate(_SYMBOLS):
        for j in range(_N_BARS):
            px = 10.0 + i + j * 0.01
            rows.append((sym, base + dt.timedelta(days=j), px, px, px, px, 1e6))
    con.executemany("INSERT INTO daily_kline VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    return con


_SYMBOLS = ["600001", "600002", "600003", "600004", "600005"]

_NAMES = {
    "600001": "正常股",
    "600002": "ST海王",      # ① ST
    "600003": "*ST国华",     # ① *ST
    "600004": "退市创兴",    # ② 退市整理期（名字含「退」）
    "600005": None,          # 无名称（不得被误杀）
}


@pytest.fixture()
def con():
    c = _make_con()
    yield c
    c.close()


def _book(con, exclude_st=True, exclude_retire=True) -> set:
    book = load_book(con, 0.0, exclude_st, dict(_NAMES), min_days=_MIN_DAYS,
                     verbose=False, exclude_retire=exclude_retire)
    return set(book)


def test_default_excludes_both(con):
    """默认口径：ST 与「退」都要被剔掉（= 修复前的行为，必须保持）。"""
    got = _book(con, True, True)
    assert got == {"600001", "600005"}, got


def test_include_st_keeps_out_retire(con):
    """🔴 核心：放回 ST/*ST，但「退」必须仍被挡在门外（两者解耦）。"""
    got = _book(con, exclude_st=False, exclude_retire=True)
    assert "600002" in got, "ST 股未被放回"
    assert "600003" in got, "*ST 股未被放回"
    assert "600004" not in got, "「退」股被 ST 开关连带放回 —— 两个开关未解耦！"


def test_include_retire_keeps_out_st(con):
    """反向：只放回「退」时，ST/*ST 仍应被剔掉。"""
    got = _book(con, exclude_st=True, exclude_retire=False)
    assert "600004" in got
    assert "600002" not in got and "600003" not in got


def test_both_switches_off_keeps_all(con):
    """两个都关 → 全放回（含无名称股，不得误杀）。"""
    got = _book(con, exclude_st=False, exclude_retire=False)
    assert got == set(_SYMBOLS), got


def test_positional_caller_compat(con):
    """第 4 个位置参数必须仍是 ``names``（既有调用点都这么传）。"""
    book = load_book(con, 0.0, True, dict(_NAMES), _MIN_DAYS, False)
    assert set(book) == {"600001", "600005"}


def test_none_name_is_not_string_matched(con):
    """无名称股不参与 ST/退 匹配（``astype(str)`` 后是 'None'）。"""
    got = _book(con, exclude_st=False, exclude_retire=False)
    assert "600005" in got
