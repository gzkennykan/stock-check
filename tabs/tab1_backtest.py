"""Tab 1: 单策略回测"""
import streamlit as st
from datetime import datetime
from backtest_utils import run_single_backtest, display_metric_cards, display_benchmark_metrics, get_trade_list
from visualization.plotly_charts import plot_equity_drawdown, plot_kline
from utils import render_table


def _store_backtest_meta(symbol, strategy_name, params, start_date, end_date):
    """保存回测元信息到 session_state"""
    st.session_state["bt_symbol"] = symbol
    st.session_state["bt_strategy"] = strategy_name
    st.session_state["bt_params"] = dict(params)
    st.session_state["bt_start"] = start_date.strftime("%Y-%m-%d")
    st.session_state["bt_end"] = end_date.strftime("%Y-%m-%d")
    st.session_state["bt_time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def render():
    if st.session_state.get("work_mode", "回测") != "回测":
        st.info("请先在侧边栏切换到「📊 回测工作台」模式")
        return

    symbol = st.session_state.get("symbol", "")
    strategy_name = st.session_state.get("strategy_name", "")
    strategy_cls = st.session_state.get("strategy_cls")
    params = st.session_state.get("params", {})
    start_date = st.session_state.get("start_date")
    end_date = st.session_state.get("end_date")

    st.title(f"{strategy_name} — {symbol or '请选择股票'}")

    # ── 触发回测（侧边栏按钮 或 Tab 内按钮） ──
    run_triggered = st.session_state.pop("run_backtest", False)
    tab_rerun = st.button("🔄 重新运行回测", key="rerun_bt", width='stretch')

    if run_triggered or tab_rerun:
        if not symbol or not strategy_cls:
            st.warning("请先在侧边栏选择股票和策略")
        else:
            start_s = start_date.strftime("%Y-%m-%d")
            end_s = end_date.strftime("%Y-%m-%d")
            with st.spinner(f"获取 {symbol} 行情数据并运行回测..."):
                bm_code = st.session_state.get("benchmark", "000300")
                data = run_single_backtest(symbol, strategy_cls, params, start_s, end_s, bm_code,
                                           market_timing=st.session_state.get("market_timing", False))

            if data:
                st.session_state["backtest_data"] = data
                # 同步到绩效分析 Tab
                if data.get("equity") is not None:
                    bm_metrics = data.get("benchmark_metrics")
                    st.session_state["_last_backtest_result"] = {
                        "equity_curve": data["equity"],
                        "trades": data.get("result", {}).get("trades", []),
                        "symbol": symbol,
                        "strategy": strategy_name,
                        "date_range": f"{start_s} ~ {end_s}",
                        # 基准序列与元信息：供绩效页计算信息比率（IR）用，避免再查库
                        "bm_equity": data.get("bm_equity"),
                        "benchmark": bm_code,
                        "benchmark_name": (bm_metrics.benchmark_name
                                           if bm_metrics is not None else None),
                        "benchmark_error": data.get("benchmark_error"),
                    }
                _store_backtest_meta(symbol, strategy_name, params, start_date, end_date)
                st.success(f"回测完成 — {symbol} ({start_s} ~ {end_s})")
                st.rerun()
            else:
                return

    # ── 显示结果 ──
    if "backtest_data" not in st.session_state:
        st.info("请先在侧边栏配置参数并点击「🚀 运行回测」，或点击上方按钮重跑上次回测")
        return

    data = st.session_state["backtest_data"]

    # 回测元信息
    if "bt_time" in st.session_state:
        meta_cols = st.columns(4)
        with meta_cols[0]:
            st.caption(f"股票: {st.session_state.get('bt_symbol', '-')}")
        with meta_cols[1]:
            st.caption(f"策略: {st.session_state.get('bt_strategy', '-')}")
        with meta_cols[2]:
            st.caption(f"区间: {st.session_state.get('bt_start', '-')} ~ {st.session_state.get('bt_end', '-')}")
        with meta_cols[3]:
            st.caption(f"运行时间: {st.session_state.get('bt_time', '-')}")

    display_metric_cards(data["metrics"])

    # 基准对比指标
    if data.get("benchmark_metrics"):
        st.subheader("基准对比")
        display_benchmark_metrics(data["benchmark_metrics"])
    elif data.get("benchmark_error"):
        st.caption(f"⚠️ 基准数据不可用，超额/Alpha/Beta 已跳过：{data['benchmark_error']}")

    st.subheader("资金曲线 & 回撤")
    fig1 = plot_equity_drawdown(data["equity"], data.get("bm_equity"),
                                data["benchmark_metrics"].benchmark_name if data.get("benchmark_metrics") else "基准")
    st.plotly_chart(fig1, width='stretch')

    st.subheader("K线图")
    fig2 = plot_kline(data["df"].tail(120))
    st.plotly_chart(fig2, width='stretch')

    st.subheader("交易明细")
    trade_df = get_trade_list(data["result"]["strategy"])
    if not trade_df.empty:
        render_table(
            trade_df,
            pct_cols=("收益率(%)",),
            money_cols=("盈亏(元)",),
            num_cols=("开仓价", "平仓价", "数量(股)"),
            color_sign=True,
        )
    else:
        st.info("该时段内无交易记录")
