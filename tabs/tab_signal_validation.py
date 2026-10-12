"""Tab 信号验证：选股信号后验证闭环 — 统计 T+N 后真实命中率与超额收益"""
import streamlit as st
import pandas as pd
import plotly.graph_objects as go

from data.signal_tracker import validate_signals, summarize_validation
from data.database import get_signal_records
from data.factors import compute_composite_ic_series, suggest_weights_from_ic
from data.ml_factors import build_as_of_dates
from utils import round_df, rename_strict
from ui.components import conclusion_card, loading_state, significance_card
from ui.theme import UP, DOWN, FLAT, WARN, rgba


def _compute_and_cache(n: int, periods: list[int], wperiod: int) -> None:
    """算多期 IC + 权重建议，结果（含 as_of 日期）缓存进 session_state；遇 DB 锁显式提示。"""
    max_p = max(periods)
    try:
        with loading_state(
            "计算多期 IC（按 as_of 日期逐期扫描，期数越大越慢，约 0.6–1s/期；24 期可能需数分钟）",
            expected_secs=max(10, n),
        ):
            # skip_recent=max_p：丢弃最新 max_p 个交易日再按 step 步进，
            # 否则最新的 as_of 日期会因为没有足量的未来行情，对最长前向周期结构性「饿死」。
            as_of = build_as_of_dates(n_periods=n, step=20, skip_recent=max_p)
            ic = compute_composite_ic_series(as_of, forward_periods=tuple(periods))
            if ic is None or ic.empty:
                st.warning(
                    "没有可用的 as_of 日期：每个 as_of 日期都需要 ≥100 只股票在截面中，"
                    "且需有足够未来的行情来计算前向收益；本次没有任何日期同时满足，无法汇总 IC。"
                )
                return
            weights = suggest_weights_from_ic(ic, period=wperiod, metric="IC_IR")
    except Exception as e:  # noqa: BLE001 — 需精确区分 DB 锁与其它异常
        msg = str(e)
        # 仅当确实是「数据库被占用（另一个进程持有文件锁）」时才降级为提示，不吞其它错误
        if ("另一个程序正在使用此文件" in msg or "WinError 32" in msg
                or type(e).__name__ == "IOException"
                or "duckdb" in type(e).__module__.lower()):
            st.warning(
                "⚠️ 数据库/应用正在被占用（另一个程序正在使用此文件），暂时无法计算多期 IC，"
                "请稍后重试（可能是数据同步任务正在写入）。"
            )
            return
        # 其它异常：显式暴露给用户，但不让整页崩溃（下方的信号验证内容仍需渲染）
        st.error(f"⚠️ 计算多期 IC 时出错：{msg[:200]}")
        return

    # 缓存写在独立命名空间 sv_icc_*（c = cache）下，**绝不能复用 sv_ic_n / sv_ic_periods**：
    # 那两个键已被上方 selectbox / multiselect 占用，Streamlit 对「已实例化 widget 的 key」赋值
    # 会直接抛 StreamlitAPIException，导致整个区块的计算按钮不可用（曾真实发生）。
    # 同时也刻意放在 try 之外——缓存写入是确定性动作，不该被 except 吞成「计算出错」。
    st.session_state.sv_icc_n = n
    st.session_state.sv_icc_periods = list(periods)
    st.session_state.sv_icc_wperiod = wperiod
    st.session_state.sv_icc_as_of = as_of
    st.session_state.sv_icc_ic = ic
    st.session_state.sv_icc_weights = weights


def _build_verdict(weights: pd.DataFrame, as_of, wperiod: int):
    """结论与要点全部由数据推导，绝不硬编码「权重错」之类的判断。"""
    sig_mask = weights["显著性"].astype(str).str.startswith("显著")
    n_sig = int(sig_mask.sum())
    n_sub = len(weights)
    tvals = pd.to_numeric(weights["t统计量"], errors="coerce")
    max_abs_t = float(tvals.abs().max()) if tvals.notna().any() else 0.0
    n_dates = len(as_of) if as_of else 0

    if n_sig == 0:
        verdict = (
            "当前权重尚未被证明有效：现有样本下证据不足，暂不建议重定权、维持现状。"
            "这与「权重是错的」是两回事——只是还没有足够的统计证据去动它。"
        )
        points = [
            f"在 {n_dates} 个 as_of 日期、定权周期 T+{wperiod} 上，{n_sub} 个子分无一达到统计显著（|t|≥2）。",
            f"最大 |t 统计量| = {max_abs_t:.2f}（< 2），与 0 无显著差异，不能据此拒绝「权重无效」的原假设。",
            "稳健建议权重 = 当前权重：没有可靠正向信号支撑重定权，维持现状是反过拟合的默认选择。",
        ]
        tone = "warn"
    else:
        sig_rows = weights[sig_mask]
        named = "、".join(f"{r['子分']}（{r['方向']}）" for _, r in sig_rows.iterrows())
        verdict = (
            "存在统计显著的子分信号，但样本仍小，重定权须谨慎，且仅按「稳健建议权重」微调。"
        )
        points = [
            f"显著子分：{named}。",
            f"样本 {n_dates} 个 as_of 日期，最大 |t| = {max_abs_t:.2f}（≥2）。",
            "稳健建议权重据此微调；建议权重（IC 拟合）仅供参考，勿直接采用。",
        ]
        tone = "info"
    return verdict, points, tone


def _render_composite_ic_section() -> None:
    """评分有效性验证（多期 IC + 权重再定权）：始终渲染，独立于下方信号记录是否存在。"""
    st.subheader("🧮 评分有效性验证 · 多期 IC 与权重再定权")
    st.caption(
        "检验「综合评分」及其 5 个子分到底能不能预测未来收益：沿时间轴聚合多个 as_of 日期的"
        "横截面 IC（信息系数），并用显著性门限给出「是否值得重定权」的证据。本页不预测涨跌，"
        "只评估评分本身是否有效——以及当前手拍权重有没有被数据支持。"
    )

    n = st.selectbox(
        "期数", [3, 6, 7, 12, 18, 24], index=2, key="sv_ic_n",
        format_func=lambda x: f"{x} 期（约 {x*20} 个交易日）",
    )
    periods = st.multiselect(
        "前向周期", [1, 5, 20], default=[5, 20], key="sv_ic_periods",
        format_func=lambda x: f"T+{x}",
    )
    # 定权所用周期：限定在所选前向周期内，默认第一个
    wperiod = (
        st.selectbox("定权所用周期", periods, index=0, format_func=lambda x: f"T+{x}")
        if periods else 5
    )

    if st.button("📊 计算多期 IC 与权重建议", type="primary", key="sv_ic_run"):
        if not periods:
            st.info("请至少选择一个前向周期。")
        else:
            _compute_and_cache(n, periods, wperiod)

    # ── 渲染缓存（无论是否刚点击「计算」，都从缓存复现，避免重渲染重算）──
    ic = st.session_state.get("sv_icc_ic")
    if ic is None:
        return
    weights = st.session_state.sv_icc_weights
    as_of = st.session_state.sv_icc_as_of
    wperiod_cached = st.session_state.sv_icc_wperiod
    periods_cached = st.session_state.sv_icc_periods

    # 参数已改但未重算：明示下方是旧结果，避免「静默显示错误数据」的陷阱
    if n != st.session_state.sv_icc_n or list(periods) != list(periods_cached):
        st.caption(
            "⚠️ 下方为上次点击「计算」时的结果（当前参数已改动）。如需按新参数重算，"
            "请再次点击「📊 计算多期 IC 与权重建议」。"
        )

    # (a) 结论前置卡：判定与要点均由 _build_verdict 从数据推导
    verdict, points, tone = _build_verdict(weights, as_of, wperiod_cached)
    conclusion_card(verdict=verdict, points=points, tone=tone, title="结论")

    # (b) IC 明细表
    st.subheader("📐 多期 IC 明细")
    metric_cols = []
    for p in periods_cached:
        metric_cols += [
            f"IC_{p}d", f"RankIC_{p}d", f"IC_IR_{p}d",
            f"IC_t_{p}d", f"IC_win_rate_{p}d", f"n_dates_{p}d",
        ]
    disp = ic[["因子", "列名"] + metric_cols].copy()
    for c in disp.columns:
        if c in ("因子", "列名"):
            continue
        if c.startswith("n_dates"):
            disp[c] = disp[c].apply(lambda x: int(x) if pd.notna(x) else None)
        else:
            disp[c] = disp[c].apply(lambda x: round(float(x), 4) if pd.notna(x) else None)

    def _hl_composite(row):
        bg = f"background-color:{rgba(UP, 0.10)}" if row["因子"] == "composite" else ""
        return [bg for _ in row]

    st.dataframe(disp.style.apply(_hl_composite, axis=1), width="stretch", hide_index=True)
    st.caption(
        "前向收益 = close[D+p]/close[D] − 1，基于 daily_kline 的前复权（qfq）价计算，正是想要的口径。"
        "IC_t 是「均值 IC 的 t 统计量」= IC_IR × √n；|t|<2 表示与 0 无显著差异（不可信）。"
        "n_dates_{p}d 各期不同：最新 as_of 日期缺少更长期的未来行情，对长前向周期结构性无贡献，"
        "故长周期的有效日期数会更少。高亮行 composite = 实际在用的综合分。"
    )

    # (c) IC 柱状图（CN 红涨绿跌，零轴 + ±0.03 阈值线）
    st.subheader("📊 IC 柱状图（定权周期）")
    ic_col = f"IC_{wperiod_cached}d"
    bar = ic[["因子", ic_col]].copy()
    xs = bar["因子"].tolist()
    ys = pd.to_numeric(bar[ic_col], errors="coerce").fillna(0.0).tolist()
    colors = [UP if v > 0 else DOWN for v in ys]
    fig = go.Figure()
    fig.add_trace(go.Bar(
        x=xs, y=ys, marker_color=colors,
        text=[f"{v:+.4f}" for v in ys], textposition="outside",
    ))
    fig.add_hline(y=0, line_dash="dash", line_color=FLAT, annotation_text="零轴")
    fig.add_hline(y=0.03, line_dash="dash", line_color=WARN,
                  annotation_text="IC=+0.03 有预测力阈值")
    fig.add_hline(y=-0.03, line_dash="dash", line_color=WARN,
                  annotation_text="IC=−0.03 反向阈值")
    fig.update_layout(
        height=420, margin=dict(l=20, r=20, t=30, b=60),
        xaxis_title="评分目标（5 子分 + composite）",
        yaxis_title=f"均值 IC（T+{wperiod_cached}）",
        yaxis=dict(zeroline=False),
    )
    st.plotly_chart(fig, width="stretch")
    st.caption(
        f"颜色按 CN 习惯：{UP} 红 = IC>0（因子正向预测），{DOWN} 绿 = IC<0。"
        "柱越高越有预测力；±0.03 是「具备可行动预测力」的常用门槛。composite 行即综合分本身。"
    )

    # (d) 权重对比表
    st.subheader("⚖️ 权重再定权建议")
    wcols = [
        "子分", "当前权重", "等权参考", "建议权重", "稳健建议权重",
        "差值(稳健-当前)", "方向", "显著性", "t统计量", "说明",
    ]
    wdisp = weights[wcols].copy()
    for c in ["当前权重", "等权参考", "建议权重", "稳健建议权重", "差值(稳健-当前)"]:
        wdisp[c] = wdisp[c].apply(lambda x: f"{x*100:+.1f}%" if pd.notna(x) else "N/A")
    wdisp["t统计量"] = wdisp["t统计量"].apply(lambda x: f"{x:.2f}" if pd.notna(x) else "N/A")
    st.dataframe(wdisp, width="stretch", hide_index=True)
    st.caption(
        "当前权重 = 手拍默认（COMPOSITE_DEFAULT_WEIGHTS），唯一真相源。"
        "建议权重 = 朴素 IC 拟合数，仅作参考、不主张据此行动（小样本过拟合风险高）。"
        "稳健建议权重 = 真正要据此行动的数：除非有子分达到统计显著，否则它恒等于当前权重（维持现状）。"
    )

    # (e) as_of 日期与 skip_recent 说明
    st.caption(
        "使用的 as_of 日期（升序）："
        + (", ".join(as_of) if as_of else "无")
    )
    st.caption(
        f"取数时 skip_recent = max(前向周期) = {max(periods_cached)}：先丢弃最新 {max(periods_cached)} 个"
        "交易日再按 20 日步进，确保每一个 as_of 日期都有足量的未来行情去算最长前向周期，"
        "否则最新日期会结构性「饿死」、对长周期零贡献。"
    )


def render():
    st.title("📊 信号后验证")
    st.caption("记录每日选股信号 → T+N 交易日后统计真实命中率与超额收益（vs 沪深300）")

    # 口径裁定卡：本页会出现「命中率 / 超额 / IC」等有效性结论，最易被误读成
    # 「选股有没有 alpha」——故在正文第 1 行先把唯一决策口径钉死。
    significance_card()

    # ── 评分有效性验证（多期 IC + 权重再定权）── 始终渲染，独立于下方信号记录 ──
    _render_composite_ic_section()

    st.divider()

    # ── 既有：信号后验证 ──
    fwd_days = st.multiselect(
        "验证周期", [1, 5, 20], default=[5, 20],
        format_func=lambda x: f"T+{x}", key="sv_periods",
    )
    if not fwd_days:
        st.info("请至少选择一个验证周期")
        return

    recs = get_signal_records()
    if recs.empty:
        st.info("暂无信号记录。请先到「智能选股」页点击「📝 记录信号」。")
        return

    # ── 汇总统计 ──
    summary = summarize_validation(forward_days=tuple(fwd_days))
    if summary.empty:
        st.warning("信号记录数据不足（可能尚无 T+N 之后的行情），暂时无法验证。")
    else:
        st.subheader("📈 汇总统计（按来源 × 周期）")
        st.dataframe(round_df(summary), width='stretch', hide_index=True)
        st.caption("命中率 = 前向收益 > 0 的比例；超额胜率 = 跑赢沪深300 的比例")

    # ── 信号明细 ──
    st.subheader("📋 信号明细")
    detail = validate_signals(forward_days=tuple(fwd_days))
    if detail.empty:
        st.info("明细暂无数据（信号日后行情不足）。")
    else:
        show = detail.copy()
        for c in ("fwd_return", "bench_return", "excess_return"):
            if c in show.columns:
                show[c] = show[c].apply(lambda x: f"{x*100:+.2f}%" if pd.notna(x) else "N/A")
        # validate_signals 每行都写全这 8 个键（data/signal_tracker.py:98-107）→ 全部必需。
        show = rename_strict(show, {
            "signal_date": "信号日", "symbol": "代码", "name": "名称",
            "source": "来源", "forward_days": "周期",
            "fwd_return": "前向收益", "bench_return": "基准收益", "excess_return": "超额收益",
        }, where="tabs/tab_signal_validation.py:信号明细")
        st.dataframe(show, width='stretch', hide_index=True)

    # ── 最近记录 ──
    st.subheader("🕐 最近信号记录")
    recent = recs.head(100).copy()
    recent["signal_date"] = recent["signal_date"].dt.strftime("%Y-%m-%d")
    # get_signal_records 的 SQL 固定选出这 6 列（data/database.py:932-933）→ 全部必需。
    recent = rename_strict(recent, {
        "signal_date": "信号日", "symbol": "代码", "name": "名称",
        "source": "来源", "signal_price": "信号价", "score": "评分",
    }, where="tabs/tab_signal_validation.py:最近信号记录")
    st.dataframe(round_df(recent), width='stretch', hide_index=True)
