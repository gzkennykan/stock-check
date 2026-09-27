"""
风险指标计算：年化收益率、夏普比率、最大回撤、波动率、胜率、Calmar比率
"""
from dataclasses import dataclass
import numpy as np
import pandas as pd

from config import RISK_FREE_RATE, TRADING_DAYS_PER_YEAR, MIN_YEARS_FLOOR

# 零波动判据容差。⚠️ 绝不能用 ``sd == 0`` 判零波动：``np.std`` 对等值序列因浮点
# 累加误差会得到 ~1e-18（如 [0.01]*10 → sd≈1.8e-18），判据被击穿 → 除以近零数 →
# 天文数字夏普（[0.01]*10 曾返回 8.58e16）。日频收益的 sd 量级在 1e-3~1e-1，
# 1e-12 远低于任何真实波动率，不会误杀真实数据。
_ZERO_VOL_TOL = 1e-12


def compute_sharpe(returns, rf: float | None = None,
                   periods: int | None = None, ddof: int = 1) -> float | None:
    """夏普比率单一入口。rf 年化→日按算术折算；ddof 默认 1（样本）。

    口径（全库唯一）::

        SR = ( mean(r) − rf/periods ) / std(r, ddof=ddof) × sqrt(periods)

    参数:
        returns: 日收益序列（list / np.ndarray / pd.Series 均可）。
        rf: 年化无风险利率；None -> ``config.RISK_FREE_RATE``。
        periods: 年化周期数（交易日数）；None -> ``config.TRADING_DAYS_PER_YEAR``。
        ddof: 标准差自由度；默认 1（样本标准差）。

    返回:
        夏普比率；样本不足（<2）或零波动时返回 ``None``（由消费方显示 N/A）。
    """
    rf = RISK_FREE_RATE if rf is None else rf
    periods = TRADING_DAYS_PER_YEAR if periods is None else periods
    arr = np.asarray(returns, dtype=float)
    arr = arr[~np.isnan(arr)]
    if arr.size < 2:
        return None
    sd = arr.std(ddof=ddof)
    # 用容差而非 ``sd == 0``（见 _ZERO_VOL_TOL 说明：浮点噪声会击穿 == 判据）
    if not np.isfinite(sd) or sd < _ZERO_VOL_TOL:
        return None
    return float((arr.mean() - rf / periods) / sd * np.sqrt(periods))


def rolling_sharpe_series(returns, window: int = 60,
                          rf: float | None = None, ddof: int = 1):
    """滚动夏普：逐窗调 compute_sharpe，保证与总夏普同口径。

    参数:
        returns: 日收益 ``pd.Series``（带 DatetimeIndex）。
        window: 滚动窗口长度（交易日）。
        rf: 年化无风险利率；None -> ``config.RISK_FREE_RATE``。
        ddof: 标准差自由度；默认 1。

    返回:
        与原索引对齐的滚动夏普 ``pd.Series``（窗口内样本不足或零波动时为 NaN）。
    """
    return returns.rolling(window).apply(
        lambda w: compute_sharpe(w, rf=rf, ddof=ddof), raw=True)


def compute_information_ratio(strategy_returns, benchmark_returns,
                              periods: int | None = None,
                              ddof: int = 1) -> tuple[float | None, float | None]:
    """信息比率 + 跟踪误差单一入口。口径见 GIPS 现行标准（全库唯一）。

    口径::

        active  = r_p − r_b                        （按 index 对齐后）
        TE      = std(active, ddof=ddof) × sqrt(periods)
        IR      = mean(active) × periods / TE

    等价写法 ``IR = mean(active) / std(active, ddof=ddof) × sqrt(periods)``。
    分子是**算术**年化超额（**不是** CAGR 差）：GIPS 现行标准已用 **算术**均值差
    取代旧的**几何**均值差（NBIM《GIPS 合规手册》Information Ratio 脚注 1）。
    本指标与无风险利率 ``rf`` 无关——超额仅相对基准，不再扣 rf。

    参数:
        strategy_returns: 策略日收益（``list`` / ``np.ndarray`` / ``pd.Series``）。
        benchmark_returns: 基准日收益（同上）。两个入参若**均为** ``pd.Series``，
            按 ``index.intersection`` 对齐后配对（可消除「等长但日期不相交」的误算）；
            否则退化为按位置配对，此时**要求等长**，不等长直接返回 ``(None, None)``。
        periods: 年化周期数（交易日数）；None -> ``config.TRADING_DAYS_PER_YEAR``。
        ddof: 标准差自由度；默认 1（样本标准差，GIPS 用 n−1）。

    返回:
        ``(信息比率, 跟踪误差)``。以下情形返回 ``(None, None)``（由消费方显示 N/A）：
        无法对齐、**任一侧 index 非唯一（含重复）**、有效样本不足（<2）、``TE`` 非有限
        或 < ``_ZERO_VOL_TOL``（零波动）。返回值**不取整**。

        关于重复 index：日收益序列按定义应「一日一值」，index 唯一。若任一侧 index 非唯一，
        ``.loc`` 的配对语义多义（同一日期会被展开成多行），两侧重复次数不对称时更会直接
        抛 ``ValueError``。此处选择**拒绝而非猜测**：直接返回 ``(None, None)``，而非用
        ``drop_duplicates()`` 静默丢数据（后者比返回 None 更糟）。
    """
    periods = TRADING_DAYS_PER_YEAR if periods is None else periods

    # ① 按 index 对齐优先：两个 Series 取交集，消除「仅比长度、按位置相减」的误算
    if isinstance(strategy_returns, pd.Series) and isinstance(benchmark_returns, pd.Series):
        # 重复 index 下 .loc 配对多义（不对称时还会抛 ValueError）→ 拒绝，返回 None
        if not strategy_returns.index.is_unique or not benchmark_returns.index.is_unique:
            return None, None
        common = strategy_returns.index.intersection(benchmark_returns.index)
        rp = strategy_returns.loc[common].to_numpy(dtype=float)
        rb = benchmark_returns.loc[common].to_numpy(dtype=float)
    else:
        # ② 非 Series 退化为按位置配对，但必须等长
        rp = np.asarray(strategy_returns, dtype=float)
        rb = np.asarray(benchmark_returns, dtype=float)
        if rp.size != rb.size:
            return None, None

    active = rp - rb
    active = active[~np.isnan(active)]
    if active.size < 2:
        return None, None

    te = float(active.std(ddof=ddof) * np.sqrt(periods))
    # 用容差而非 ``te == 0``（见 _ZERO_VOL_TOL 说明：浮点噪声会击穿 == 判据）
    if not np.isfinite(te) or te < _ZERO_VOL_TOL:
        return None, None

    ir = float(active.mean() * periods / te)
    return ir, te


@dataclass
class MetricsResult:
    total_return: float
    annual_return: float
    sharpe_ratio: float | None
    max_drawdown: float
    max_drawdown_duration: int
    annual_volatility: float
    win_rate: float | None
    profit_loss_ratio: float | None
    calmar_ratio: float | None
    total_trades: int
    start_value: float
    end_value: float


def _compute_drawdowns(equity: pd.Series) -> tuple[float, int]:
    """计算最大回撤比例和最长回撤持续时间"""
    rolling_max = equity.cummax()
    drawdown = (equity - rolling_max) / rolling_max
    max_dd = drawdown.min()

    # 计算最长回撤持续时间
    in_dd = drawdown < 0
    max_duration = 0
    current_duration = 0
    for val in in_dd:
        if val:
            current_duration += 1
            max_duration = max(max_duration, current_duration)
        else:
            current_duration = 0

    return abs(max_dd), max_duration


def compute_metrics(returns: list[float] | None,
                    equity_curve: pd.Series | None,
                    start_value: float,
                    end_value: float,
                    trades_result: dict | None = None) -> MetricsResult:
    """从回测结果计算所有风险指标"""
    total_return = (end_value / start_value) - 1

    # 年化收益率
    if equity_curve is not None and len(equity_curve) > 1:
        days = (equity_curve.index[-1] - equity_curve.index[0]).days
        # 分母 365.0 = 日历天/年（days 是自然日跨度）；常数 252 是**年化周期数**
        # （config.TRADING_DAYS_PER_YEAR）。二者语义不同、并存不悖：下限走
        # MIN_YEARS_FLOOR（= 1 个交易日折年），不是年化周期数。
        years = max(days / 365.0, MIN_YEARS_FLOOR)
        annual_ret = (1 + total_return) ** (1.0 / years) - 1
    else:
        annual_ret = total_return

    # 夏普比率（统一走公共入口 compute_sharpe，默认口径 rf=config.RISK_FREE_RATE, ddof=1）
    daily_returns = None
    if returns and len(returns) > 1:
        arr = np.array(returns)
        daily_returns = arr
        sharpe = compute_sharpe(arr, ddof=1)
    else:
        sharpe = None

    # 最大回撤
    if equity_curve is not None and len(equity_curve) > 0:
        max_dd, max_dd_duration = _compute_drawdowns(equity_curve)
    else:
        max_dd, max_dd_duration = 0.0, 0

    # 年化波动率
    # ddof=1（样本标准差）：与 data/performance.py(:159 pandas .std 默认 1)、
    # backtest/portfolio.py 对齐，避免同一策略在 Tab1 与绩效页屏幕末位不一致。
    if daily_returns is not None and len(daily_returns) > 1:
        annual_vol = float(daily_returns.std(ddof=1) * np.sqrt(TRADING_DAYS_PER_YEAR))
    else:
        annual_vol = 0.0

    # 交易分析
    win_rate = None
    pl_ratio = None
    total_trades = 0
    if trades_result:
        total = trades_result.get("total", {})
        total_trades = total.get("total", 0) if isinstance(total, dict) else 0
        won = trades_result.get("won", {})
        lost = trades_result.get("lost", {})
        won_total = won.get("total", 0) if isinstance(won, dict) else 0
        lost_total = lost.get("total", 0) if isinstance(lost, dict) else 0
        if total_trades > 0:
            win_rate = won_total / total_trades
        if lost_total > 0 and isinstance(won, dict) and isinstance(lost, dict):
            avg_win = won.get("pnl", {}).get("average", 0) if isinstance(won.get("pnl"), dict) else 0
            avg_loss = abs(lost.get("pnl", {}).get("average", 0)) if isinstance(lost.get("pnl"), dict) else 0
            if avg_loss > 0:
                pl_ratio = avg_win / avg_loss

    # Calmar 比率
    calmar = (annual_ret / max_dd) if max_dd > 0 else None

    return MetricsResult(
        total_return=total_return,
        annual_return=annual_ret,
        sharpe_ratio=sharpe,
        max_drawdown=max_dd,
        max_drawdown_duration=max_dd_duration,
        annual_volatility=annual_vol,
        win_rate=win_rate,
        profit_loss_ratio=pl_ratio,
        calmar_ratio=calmar,
        total_trades=total_trades,
        start_value=start_value,
        end_value=end_value,
    )


@dataclass
class BenchmarkResult:
    benchmark_return: float
    benchmark_annual_return: float
    alpha: float
    beta: float
    information_ratio: float | None
    tracking_error: float | None
    excess_return: float
    benchmark_name: str


def compute_benchmark_metrics(
    strategy_equity: pd.Series,
    benchmark_close: pd.Series,
    initial_cash: float,
    benchmark_name: str = "基准",
) -> BenchmarkResult | None:
    if strategy_equity is None or benchmark_close is None:
        return None
    if len(strategy_equity) < 2 or len(benchmark_close) < 2:
        return None

    common_dates = strategy_equity.index.intersection(benchmark_close.index)
    if len(common_dates) < 2:
        return None

    eq_aligned = strategy_equity.loc[common_dates]
    bm_aligned = benchmark_close.loc[common_dates]

    bm_equity = initial_cash * (bm_aligned / bm_aligned.iloc[0])

    strat_rets = eq_aligned.pct_change().dropna()
    bm_rets = bm_equity.pct_change().dropna()

    common = strat_rets.index.intersection(bm_rets.index)
    if len(common) < 2:
        return None
    strat_rets = strat_rets.loc[common]
    bm_rets = bm_rets.loc[common]

    cov_matrix = np.cov(strat_rets, bm_rets)
    beta = cov_matrix[0, 1] / cov_matrix[1, 1] if cov_matrix[1, 1] > 0 else 1.0

    days = (common[-1] - common[0]).days
    # 365.0 = 日历天/年（自然日跨度分母）；下限 MIN_YEARS_FLOOR（= 1 个交易日折年，
    # 语义见 config，非年化周期数），二者语义不同、并存不悖。
    years = max(days / 365.0, MIN_YEARS_FLOOR)

    strat_total = eq_aligned.iloc[-1] / eq_aligned.iloc[0] - 1
    bm_total = bm_equity.iloc[-1] / bm_equity.iloc[0] - 1
    strat_annual = (1 + strat_total) ** (1.0 / years) - 1
    bm_annual = (1 + bm_total) ** (1.0 / years) - 1

    alpha = strat_annual - beta * bm_annual

    # 信息比率 + 跟踪误差：统一走公共入口 compute_information_ratio。
    # 分子为**算术**年化超额（GIPS 现行标准），不再是旧的 (CAGR_p − CAGR_b)。
    # 下方 strat_rets / bm_rets 已按 common 索引对齐，故直接传入即可。
    information_ratio, tracking_error = compute_information_ratio(strat_rets, bm_rets)

    return BenchmarkResult(
        benchmark_return=bm_total,
        benchmark_annual_return=bm_annual,
        alpha=alpha,
        beta=beta,
        information_ratio=information_ratio,
        tracking_error=tracking_error,
        excess_return=strat_total - bm_total,
        benchmark_name=benchmark_name,
    )
