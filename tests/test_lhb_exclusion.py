# -*- coding: utf-8 -*-
"""M37 守卫：龙虎榜剔除掩码 ``compute_lhb_exclusion``。

🔴 证伪力映射
--------------
* 把 `days<=0` 短路删掉 → 用例 1 红（默认行为被改）。
* 把窗口方向写反（d < event）→ 用例 2 红。
* 用「事件日之后」而不是「事件日 T 起」→ 用例 3 红（T+1 买入未被拦）。
* 忘记按 symbol 分组、全局取最近事件 → 用例 4 红（无事件股被误杀）。
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tools.portfolio_backtest import compute_lhb_exclusion  # noqa: E402

START = datetime(2026, 1, 1)
DATES = np.array([np.datetime64(START) + np.timedelta64(i, "D") for i in range(60)],
                 dtype="datetime64[ns]")


class _FakeCon:
    """只实现 execute().fetchdf() 的最小替身。"""

    def __init__(self, df: pd.DataFrame):
        self._df = df

    def execute(self, _sql):
        return self

    def fetchdf(self) -> pd.DataFrame:
        return self._df


def _panel():
    return {
        "AAA": {"dates": DATES},
        "BBB": {"dates": DATES},
    }


def _con(events):
    df = pd.DataFrame({
        "symbol": [e[0] for e in events],
        "trade_date": pd.to_datetime([e[1] for e in events]),
    })
    return _FakeCon(df)


def test_disabled_returns_all_false():
    """days=0 → 全 False（默认行为与改造前逐位一致）。"""
    out = compute_lhb_exclusion(_con([("AAA", "2026-01-11")]), _panel(), days=0)
    assert not out["AAA"].any() and not out["BBB"].any()


def test_window_covers_event_day_and_30_days_after():
    """事件日 T 起、含 T 与 T+30，共 31 天被标记；T-1 与 T+31 不标记。"""
    out = compute_lhb_exclusion(_con([("AAA", "2026-01-11")]), _panel(), days=30)
    a = out["AAA"]
    assert not a[9], "T-1 不该被标记"
    assert a[10], "T 当天必须标记（因为买入发生在 T+1）"
    assert a[40], "T+30 仍在窗口内"
    assert not a[41], "T+31 已出窗口"
    assert int(a.sum()) == 31, f"应为 31 天，实际 {int(a.sum())}"


def test_event_day_itself_is_blocked():
    """上榜日 T 的行必须被标记 —— 否则 T+1 开盘会买入（正是负超额窗口）。"""
    out = compute_lhb_exclusion(_con([("AAA", "2026-01-11")]), _panel(), days=30)
    assert bool(out["AAA"][10]) is True


def test_symbol_without_event_untouched():
    """没有上榜记录的股票一律 False（不能因为别的股票有事件就被误杀）。"""
    out = compute_lhb_exclusion(_con([("AAA", "2026-01-11")]), _panel(), days=30)
    assert not out["BBB"].any()


def test_no_events_table_empty():
    """表里没有任何事件 → 全 False，不报错。"""
    out = compute_lhb_exclusion(_con([]), _panel(), days=30)
    assert not any(v.any() for v in out.values())


def test_multiple_events_use_latest():
    """多次上榜时按「最近一次」判断：老事件过期后不再标记。"""
    events = [("AAA", "2026-01-05"), ("AAA", "2026-02-20")]
    out = compute_lhb_exclusion(_con(events), _panel(), days=10)
    # 1/5 起 10 天窗口 → 1/5..1/15 标记；2/20 起 → 2/20..3/1
    assert out["AAA"][4] and not out["AAA"][20]
    assert out["AAA"][55]          # 2/25 在第二个窗口内
