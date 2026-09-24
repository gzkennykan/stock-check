"""夏普单一入口的集成回归测试：引擎结果必须等于公共函数口径。

用一份**小样本合成行情**跑一次真实回测（不连库、不联网），断言：

1. ``result["sharpe"]`` 与 ``compute_sharpe(_strategy_returns(strat), rf, ddof=1)`` 完全一致
   （证明引擎确实改走了公共入口）；
2. 策略的 ``analyzers`` 里已**不再注册** ``sharpe``（证明 backtrader 内置分析器彻底停用）；
3. ``TimeReturn`` 的 ``returns`` 分析器仍在。
"""
import os
import sys

import numpy as np
import pandas as pd
import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from backtest.engine import run_backtest, _strategy_returns  # noqa: E402
from analysis.metrics import compute_sharpe  # noqa: E402
from config import RISK_FREE_RATE  # noqa: E402
from strategies.ma_cross import MACrossStrategy  # noqa: E402


def _make_df(n: int = 260, seed: int = 7) -> pd.DataFrame:
    """构造一段带波动的合成日线（列与生产 fetch_data 一致）。"""
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2022-01-03", periods=n)
    rets = rng.normal(0.0005, 0.02, n)
    close = 10.0 * np.cumprod(1.0 + rets)
    open_ = close * (1.0 + rng.normal(0.0, 0.002, n))
    high = np.maximum(open_, close) * (1.0 + np.abs(rng.normal(0.0, 0.003, n)))
    low = np.minimum(open_, close) * (1.0 - np.abs(rng.normal(0.0, 0.003, n)))
    vol = rng.integers(1_000_000, 5_000_000, n)
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": vol},
        index=idx,
    )


@pytest.fixture(scope="module")
def bt_result():
    """跑一次真实小回测，模块内复用（省时）。"""
    df = _make_df()
    result = run_backtest(
        MACrossStrategy, df,
        {"fast_period": 5, "slow_period": 20},
        symbol="600000", name="测试股",
    )
    assert "error" not in result, result.get("error")
    return result


def test_engine_sharpe_equals_common_entry(bt_result):
    """引擎 result['sharpe'] 必须等于公共入口在同收益序列上的取值。"""
    strat = bt_result["strategy"]
    expected = compute_sharpe(_strategy_returns(strat), rf=RISK_FREE_RATE, ddof=1)
    got = bt_result["sharpe"]
    if expected is None:
        assert got is None
    else:
        assert got == pytest.approx(expected, abs=1e-12)
        # 合成数据有波动，正常应算出非 None 的夏普
        assert got is not None


def test_sharpe_analyzer_removed(bt_result):
    """backtrader 内置 SharpeRatio 分析器必须已停用。"""
    strat = bt_result["strategy"]
    names = set(strat.analyzers.getnames())
    assert "sharpe" not in names, f"仍注册了 sharpe 分析器: {names}"
    # 其它分析器仍在
    assert {"returns", "drawdown", "trades"} <= names, names


def test_returns_series_is_clean_floats(bt_result):
    """_strategy_returns 返回纯 float 序列，且与请求的日收益数量一致。"""
    strat = bt_result["strategy"]
    rets = _strategy_returns(strat)
    assert isinstance(rets, list)
    assert all(isinstance(v, float) for v in rets)
    assert len(rets) > 1
