"""夏普比率口径统一回归测试 —— 全库唯一公式的「金标准」哨兵。

唯一口径::

    SR = ( mean(r) − rf/252 ) / std(r, ddof=1) × sqrt(252)

固定序列 ``r = [0.01, -0.02, 0.03, 0.00, 0.01]`` 的 (rf, ddof) -> SR oracle 由
Lead 独立复算（见下 ``_ORACLE``）。本测试对**三种最易犯的错法**具备证伪力：

    * ddof 写成 0            → 5.745740（本表 (0.03, 0) 一格）
    * 忘记扣无风险利率        → 5.243177（本表 (0.00, 1) 一格）
    * rf 误用 1% 而非 3%      → 5.208500（本表 (0.01, 1) 一格）

只要实现退化成上述任一种，默认断言 ``compute_sharpe(r) == 5.139146`` 立即变红。
"""
import os
import sys

import numpy as np
import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from analysis.metrics import compute_sharpe, compute_metrics  # noqa: E402

# 固定收益序列（5 个交易日，简单收益）
R = [0.01, -0.02, 0.03, 0.00, 0.01]

# (rf, ddof) -> 期望 SR；由 Lead 独立复算，勿改。
_ORACLE = {
    (0.00, 0): 5.862051,
    (0.00, 1): 5.243177,
    (0.01, 0): 5.823280,
    (0.01, 1): 5.208500,
    (0.03, 0): 5.745740,
    (0.03, 1): 5.139146,   # ← 默认口径
}


def test_default_convention_is_full_oracle():
    """默认口径（rf=0.03, ddof=1）必须等于 5.139146 —— 核心金标准。"""
    assert compute_sharpe(R) == pytest.approx(5.139146, abs=1e-6)


@pytest.mark.parametrize("rf,ddof,expected", [
    (rf, ddof, sr) for (rf, ddof), sr in _ORACLE.items()
])
def test_oracle_table(rf, ddof, expected):
    """全表逐格核对，覆盖 rf∈{0,1%,3%} × ddof∈{0,1} 六种组合。"""
    assert compute_sharpe(R, rf=rf, ddof=ddof) == pytest.approx(expected, abs=1e-6)


def test_catches_ddof_zero_regression():
    """证伪：若 ddof 被写成 0，默认断言口径会落到 5.745740。"""
    assert compute_sharpe(R, rf=0.03, ddof=0) == pytest.approx(5.745740, abs=1e-6)
    assert compute_sharpe(R, rf=0.03, ddof=0) != pytest.approx(5.139146, abs=1e-4)


def test_catches_missing_rf_regression():
    """证伪：若忘记扣无风险利率（rf=0），默认口径会落到 5.243177。"""
    assert compute_sharpe(R, rf=0.0, ddof=1) == pytest.approx(5.243177, abs=1e-6)
    assert compute_sharpe(R, rf=0.0, ddof=1) != pytest.approx(5.139146, abs=1e-4)


def test_catches_wrong_rf_regression():
    """证伪：若 rf 误用 1%，默认口径会落到 5.208500。"""
    assert compute_sharpe(R, rf=0.01, ddof=1) == pytest.approx(5.208500, abs=1e-6)
    assert compute_sharpe(R, rf=0.01, ddof=1) != pytest.approx(5.139146, abs=1e-4)


def test_empty_and_single_point_return_none():
    """空序列 / 单点样本 → None（消费方显示 N/A）。"""
    assert compute_sharpe([]) is None
    assert compute_sharpe([0.01]) is None


def test_zero_volatility_returns_none():
    """零波动序列 → None（分母为 0，不产生 inf/nan）。"""
    assert compute_sharpe([0.01, 0.01, 0.01, 0.01]) is None
    assert compute_sharpe([0.0, 0.0, 0.0]) is None


def test_zero_volatility_float_noise_returns_none():
    """F-A 回归：等值序列的 np.std 存在浮点噪声(~1e-18)，``sd == 0`` 判据会被击穿。

    修复前 ``compute_sharpe([0.01]*10)`` 返回 ~8.58e16（天文数字）而非 None；
    修复后必须严格为 None。
    """
    assert compute_sharpe([0.01] * 10) is None
    assert compute_sharpe(np.full(10, 0.02)) is None
    assert compute_sharpe(list(np.full(20, -0.005))) is None


def test_zero_vol_judge_has_falsification_power():
    """证伪：直接证明浮点噪声确实非零——若用 ``sd == 0`` 会漏判。"""
    sd_relaxed = np.asarray([0.01] * 10).std(ddof=1)
    assert sd_relaxed != 0.0           # 噪声非零 → ==0 判据失效
    assert sd_relaxed < 1e-12          # 但落在容差内 → 新判据能兜住
    # 对照：恰好算得精确 0 的短序列（旧测试之所以假绿的原因）
    assert np.asarray([0.01] * 4).std(ddof=1) == 0.0


def test_nan_values_are_filtered():
    """NaN 被剔除后再计算，等价于不含 NaN 的序列。"""
    with_nan = [0.01, float("nan"), -0.02, 0.03, 0.00, 0.01]
    assert compute_sharpe(with_nan) == pytest.approx(compute_sharpe(R), abs=1e-9)


def test_accepts_pandas_series():
    """接受 pandas.Series 输入（消费方 data/performance.py 直接传 .values，亦兼容本形）。"""
    pd = pytest.importorskip("pandas")
    s = pd.Series(R)
    assert compute_sharpe(s) == pytest.approx(5.139146, abs=1e-6)


def test_defaults_come_from_config():
    """无参默认值必须来自 config：rf=0.03、periods=252。"""
    from config import RISK_FREE_RATE, TRADING_DAYS_PER_YEAR
    assert RISK_FREE_RATE == 0.03
    assert TRADING_DAYS_PER_YEAR == 252
    assert compute_sharpe(R) == pytest.approx(
        compute_sharpe(R, rf=RISK_FREE_RATE, periods=TRADING_DAYS_PER_YEAR, ddof=1),
        abs=1e-9)


# ────────────────── F-D：年化波动率改 ddof=1（统一口径） ──────────────────

def test_annual_volatility_uses_ddof1():
    """契约：annual_volatility == np.std(returns, ddof=1) * sqrt(252)。

    compute_metrics 内部 daily_returns 是 np.array，其 .std() 默认 ddof=0；
    F-D 已显式改为 ddof=1，与 data/performance.py / backtest/portfolio.py 对齐。
    """
    r = [0.001, -0.002, 0.003, 0.0, -0.001, 0.002]
    m = compute_metrics(returns=r, equity_curve=None, start_value=1.0, end_value=1.0)
    expected = float(np.std(np.array(r), ddof=1) * np.sqrt(252))
    assert m.annual_volatility == pytest.approx(expected, abs=1e-12)


def test_annual_volatility_ddof0_vs_ddof1_differ():
    """证伪力：n=252 样本上 ddof=0 与 ddof=1 确实不同 → 断言非恒真。"""
    rng = np.random.default_rng(0)
    r = rng.normal(0.0, 0.01, 252)
    v0 = float(np.std(r, ddof=0) * np.sqrt(252))
    v1 = float(np.std(r, ddof=1) * np.sqrt(252))
    assert v0 != v1
    # 二者仅差 ddof 归一因子 sqrt(N/(N-1))
    assert v1 == pytest.approx(v0 * np.sqrt(252 / 251), rel=1e-9)
    # 契约：compute_metrics 产出的是 ddof=1 的那一个
    m = compute_metrics(returns=list(r), equity_curve=None, start_value=1.0, end_value=1.0)
    assert m.annual_volatility == pytest.approx(v1, abs=1e-12)

