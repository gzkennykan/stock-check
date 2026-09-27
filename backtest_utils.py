"""
回测公共函数：数据加载、指标展示、交易明细
"""
import inspect

import streamlit as st
import pandas as pd
from data.fetcher import fetch_data, fetch_benchmark
from backtest.engine import run_backtest, _strategy_returns
from analysis.metrics import compute_metrics, compute_benchmark_metrics, compute_sharpe
from config import (INITIAL_CASH, DEFAULT_BENCHMARK, COST_PROFILES, DEFAULT_COST_PROFILE,
                    BENCHMARK_INDEXES, RISK_FREE_RATE)
from ui.theme import WARN


def get_cost_params() -> tuple[float, float]:
    """返回当前交易成本档对应的 ``(slippage, transfer_fee)``。

    读取 ``st.session_state["cost_profile"]``（由 ``ui/sidebar.py`` 写入）。
    档位名缺失或不在 ``config.COST_PROFILES`` 中时安全降级到默认档，**绝不抛 KeyError**。
    """
    name = st.session_state.get("cost_profile", DEFAULT_COST_PROFILE)
    profile = COST_PROFILES.get(name) or COST_PROFILES[DEFAULT_COST_PROFILE]
    return float(profile["slippage"]), float(profile["transfer_fee"])


def _call_run_backtest(strategy_cls, df, params, symbol: str, name: str) -> dict:
    """按冻结契约调用 ``run_backtest`` 并透传交易成本档。

    上游 ``backtest/engine.run_backtest`` 的 ``slippage`` / ``transfer_fee`` 形参由
    ``backtest-kernel-engineer`` 落地。若这两个形参尚未合入（T2 未到），本函数自动
    降级为旧签名调用，避免整个 UI 直接崩溃；T2 落地后即全量透传成本档。
    """
    slippage, transfer_fee = get_cost_params()
    try:
        accepts_cost = {"slippage", "transfer_fee"} <= set(
            inspect.signature(run_backtest).parameters)
    except (TypeError, ValueError):
        accepts_cost = False
    if accepts_cost:
        return run_backtest(strategy_cls, df, params, symbol=symbol, name=name,
                            slippage=slippage, transfer_fee=transfer_fee)
    return run_backtest(strategy_cls, df, params, symbol=symbol, name=name)


def get_stock_name(symbol: str) -> str:
    """查股票名称（用于 ST 识别等），失败返回空串"""
    try:
        from data.database import get_stock_name_map
        return get_stock_name_map().get(str(symbol).zfill(6), "")
    except Exception:
        return ""


@st.cache_data(ttl=3600)
def load_data(symbol: str, start: str, end: str) -> pd.DataFrame:
    try:
        return fetch_data(symbol, start, end)
    except Exception:
        return pd.DataFrame()


def get_equity_curve(strat) -> pd.Series | None:
    try:
        ana = strat.analyzers.getbyname("returns")
        if ana is None:
            return None
        rets = ana.get_analysis()
        if not rets or len(rets) < 1:
            return None
        dates = list(rets.keys())
        vals = [INITIAL_CASH]
        for dt in dates:
            vals.append(vals[-1] * (1 + rets[dt]))
        return pd.Series(vals[1:], index=dates)
    except Exception:
        return None


def get_daily_returns(strat) -> list[float]:
    try:
        ana = strat.analyzers.getbyname("returns")
        if ana is None:
            return []
        return list(ana.get_analysis().values())
    except Exception:
        return []


def run_single_backtest(symbol, strategy_cls, params, start, end,
                        benchmark_code: str = DEFAULT_BENCHMARK, market_timing: bool = False):
    """运行回测并返回 metrics + charts 数据（含基准对比）"""
    df = load_data(symbol, start, end)
    if df.empty:
        st.error(f"未能获取 {symbol} 的行情数据")
        return None

    # 大盘择时：设置仓位序列（None=关闭）
    from data.market_regime import compute_regime_series, set_regime_series
    if market_timing:
        set_regime_series(compute_regime_series(end_date=end))
    else:
        set_regime_series(None)

    kwargs = dict(params or {})
    kwargs["market_timing"] = market_timing
    result = _call_run_backtest(strategy_cls, df, kwargs,
                                symbol=str(symbol).zfill(6), name=get_stock_name(symbol))
    if "error" in result:
        st.error(result["error"])
        return None

    strat = result["strategy"]
    equity = get_equity_curve(strat)
    daily_rets = get_daily_returns(strat)

    metrics = compute_metrics(
        returns=daily_rets, equity_curve=equity,
        start_value=result["start_value"], end_value=result["end_value"],
        trades_result=result.get("trades"),
    )

    # 获取基准数据
    benchmark_df = None
    benchmark_metrics = None
    bm_equity = None
    benchmark_error = None
    try:
        benchmark_df = fetch_benchmark(benchmark_code, start, end)
        if benchmark_df is not None and not benchmark_df.empty and equity is not None:
            # 中文名从注册表取，避免加新指数时在这里再硬编码一次
            bm_label = BENCHMARK_INDEXES.get(benchmark_code, (None, benchmark_code))[1]
            bm_metrics = compute_benchmark_metrics(
                equity, benchmark_df["close"],
                INITIAL_CASH, bm_label,
            )
            if bm_metrics is not None:
                benchmark_metrics = bm_metrics
                # 构建基准权益曲线用于图表叠加
                common_dates = equity.index.intersection(benchmark_df.index)
                if len(common_dates) >= 2:
                    bm_aligned = benchmark_df["close"].loc[common_dates]
                    bm_equity = INITIAL_CASH * (bm_aligned / bm_aligned.iloc[0])
    except Exception as e:
        # 🔴 不再静默吞错：把错误文案带回 UI，明示超额/Alpha/Beta 为何缺失
        benchmark_error = str(e)[:200]

    return {
        "metrics": metrics,
        "equity": equity,
        "df": df,
        "result": result,
        "benchmark_metrics": benchmark_metrics,
        "bm_equity": bm_equity,
        "benchmark_error": benchmark_error,
    }


def _session_date_range() -> str:
    """从 ``session_state`` 取当前回测区间，返回 ``YYYY-MM-DD ~ YYYY-MM-DD``。"""
    s = st.session_state.get("start_date")
    e = st.session_state.get("end_date")
    try:
        return f"{s.strftime('%Y-%m-%d')} ~ {e.strftime('%Y-%m-%d')}"
    except Exception:
        return "区间未知"


def _closed_trade_count(trades) -> int | None:
    """从 backtrader TradeAnalyzer 结果取已平仓笔数（``total.closed``）。

    取不到返回 ``None``（绝不编造数字）；兼容不同版本里仅有 ``total.total`` 的情况。
    """
    if not trades:
        return None
    try:
        total = trades.get("total", {})
        if not isinstance(total, dict):
            return None
        if "closed" in total:
            return int(total["closed"])
        if "total" in total:
            return int(total["total"])
    except Exception:
        return None
    return None


def display_metric_cards(metrics, trades=None, date_range: str | None = None,
                         cost_profile: str | None = None) -> None:
    """绩效指标卡 + 强制披露（样本量 n / 回测区间 / 成本档 / 非预测声明）。

    参数:
        metrics: ``analysis.metrics.MetricsResult``。
        trades: 可选，backtrader TradeAnalyzer 结果；用于取 ``total.closed`` 作 n。
            缺省时回退到 ``metrics.total_trades``（与前者同源，均为已平仓笔数）。
        date_range: 可选，覆盖默认区间（默认取 ``session_state`` 的起止日期）。
        cost_profile: 可选，覆盖默认成本档名（默认取 ``session_state["cost_profile"]``）。

    注意：本函数**不改变**任何指标的计算口径，仅在展示层补充披露信息。
    """
    # ── 强制披露条：n / 区间 / 成本档 / 免责 ──
    n = _closed_trade_count(trades)
    if n is None:
        n = getattr(metrics, "total_trades", None)
    n_disp = str(n) if isinstance(n, int) else "未知"
    rng = date_range or _session_date_range()
    cost_name = cost_profile or st.session_state.get("cost_profile", DEFAULT_COST_PROFILE)
    st.caption(f"🧾 样本 n={n_disp} 笔 · 区间 {rng} · 成本档：{cost_name} · 历史回测，非预测")
    if isinstance(n, int) and n < 30:
        st.markdown(
            f"<div style='color:{WARN};font-weight:600;font-size:14px;"
            f"border-left:3px solid {WARN};padding:2px 0 2px 8px;margin:2px 0 6px;'>"
            f"⚠ 样本过小 (n={n})：统计显著性不足，指标仅供参考，请勿据此实盘。</div>",
            unsafe_allow_html=True,
        )

    # ── 指标卡（计算口径保持不变）──
    c1, c2, c3, c4 = st.columns(4)
    with c1:
        _pnl = metrics.end_value - metrics.start_value
        st.metric("累计收益率", f"{metrics.total_return:.2%}",
                  # 符号必须在首位：Streamlit 仅按首字符判正负，"¥" 开头会让亏损也被判成 UP
                  delta=f"{_pnl:+,.0f} 元",
                  delta_color="inverse",  # CN: 盈利=红、亏损=绿
                  help="delta = 区间盈亏金额")
    with c2:
        st.metric("年化收益率", f"{metrics.annual_return:.2%}")
    with c3:
        st.metric("夏普比率", f"{metrics.sharpe_ratio:.2f}" if metrics.sharpe_ratio else "N/A")
    with c4:
        st.metric("最大回撤", f"{-metrics.max_drawdown:.2%}")

    c5, c6, c7, c8 = st.columns(4)
    with c5:
        st.metric("胜率", f"{metrics.win_rate:.2%}" if metrics.win_rate else "N/A")
    with c6:
        st.metric("盈亏比", f"{metrics.profit_loss_ratio:.2f}" if metrics.profit_loss_ratio else "N/A")
    with c7:
        st.metric("交易次数", metrics.total_trades)
    with c8:
        st.metric("卡玛比率", f"{metrics.calmar_ratio:.2f}" if metrics.calmar_ratio else "N/A")


def display_benchmark_metrics(bm, error: str | None = None):
    """显示基准对比指标卡片行

    参数:
        bm: BenchmarkResult（compute_benchmark_metrics 结果），为 None 表示无基准对比。
        error: 可选，取数链路捕获的错误文案。bm 为 None 且 error 非空时显式提示，
              避免"超额/Alpha/Beta 整行无声消失"。
    """
    if bm is None:
        if error:
            st.caption(f"⚠️ 基准数据不可用，超额/Alpha/Beta 已跳过：{error}")
        else:
            st.caption("基准数据不可用，未生成基准对比。")
        return
    c1, c2, c3, c4 = st.columns(4)
    with c1:
        st.metric("超额收益 (vs 基准)", f"{bm.excess_return:+.2%}")
    with c2:
        st.metric("Alpha (年化)", f"{bm.alpha:+.2%}")
    with c3:
        st.metric("Beta", f"{bm.beta:.2f}")
    with c4:
        ir_str = f"{bm.information_ratio:.2f}" if bm.information_ratio is not None else "N/A"
        st.metric("信息比率", ir_str)

    c5, c6, c7, c8 = st.columns(4)
    with c5:
        te_str = f"{bm.tracking_error:.2%}" if bm.tracking_error is not None else "N/A"
        st.metric("跟踪误差", te_str)
    with c6:
        st.metric("基准累计收益", f"{bm.benchmark_return:.2%}")
    with c7:
        st.metric("基准年化收益", f"{bm.benchmark_annual_return:.2%}")
    with c8:
        st.caption(f"基准: {bm.benchmark_name}")


def get_trade_list(strat) -> pd.DataFrame:
    """从策略提取交易明细"""
    trades = []
    for t in strat.completed_trades:
        if isinstance(t, dict):
            entry_date = t["entry_date"]
            exit_date = t["exit_date"]
            entry_price = t["entry_price"]
            size = t["size"]
            pnl = t["pnl"]
        else:
            try:
                entry_date = t.open_datetime()
                exit_date = t.close_datetime()
                entry_price = t.price
                size = abs(t.size)
                pnl = t.pnlcomm
            except Exception:
                continue

        exit_price = entry_price + pnl / size if size else entry_price

        trades.append({
            "开仓日": entry_date,
            "平仓日": exit_date,
            "开仓价": round(entry_price, 2),
            "平仓价": round(exit_price, 2),
            "数量(股)": size,
            "盈亏(元)": round(pnl, 2),
            "收益率(%)": round(pnl / (entry_price * size) * 100, 2),
        })
    return pd.DataFrame(trades)


def optuna_objective(trial, strategy_cls, df, param_configs: list[dict], target: str,
                     symbol: str = "", name: str = ""):
    """Optuna 目标函数。param_configs 每项含 name/type/min/max/step"""
    params = {}
    for pc in param_configs:
        if pc["type"] == "float":
            params[pc["name"]] = trial.suggest_float(pc["name"], pc["min"], pc["max"], step=pc.get("step"))
        else:
            params[pc["name"]] = trial.suggest_int(pc["name"], pc["min"], pc["max"], step=pc.get("step", 1))
    params.setdefault("symbol", symbol)
    params.setdefault("name", name)

    from backtest.engine import CerebroBuilder
    builder = CerebroBuilder()
    builder.add_data(df)
    builder.add_strategy(strategy_cls, **params)
    cerebro = builder.build()
    results = cerebro.run()
    if not results:
        return -999

    strat = results[0]
    end_val = strat.broker.getvalue()
    start_val = 1000000.0
    total_ret = (end_val / start_val) - 1

    # 夏普走公共入口（单一口径），替代已停用的 backtrader SharpeRatio 分析器
    sharpe = compute_sharpe(_strategy_returns(strat), rf=RISK_FREE_RATE, ddof=1) or 0

    try:
        dd = strat.analyzers.drawdown.get_analysis().get("max", {}).get("drawdown", 0)
    except Exception:
        dd = 0

    if target == "sharpe":
        return sharpe
    elif target == "drawdown":
        return -dd
    return total_ret
