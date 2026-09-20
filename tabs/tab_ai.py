"""Tab AI: 🤖 AI 智能分析 — LLM 驱动的多维度股票解读"""
import streamlit as st
import pandas as pd
from datetime import datetime
from plotly.subplots import make_subplots
import plotly.graph_objects as go

from data.llm_analysis import (
    analyze_stock, analyze_portfolio, set_llm_config,
    get_llm_config, LLM_CONFIG,
)
from data.database import get_stock_name_map
from data.technicals import compute_full_analysis
from data.fund_flow import get_fund_flow_summary
from utils import round_df
from data.fundamental import fetch_financial_indicators
from ui.components import badge
from ui.theme import CATEGORICAL, WARN, FLAT


def _resolve_input(raw: str, name_map: dict) -> str | None:
    """解析用户输入 → 股票代码"""
    raw = raw.strip()
    if not raw:
        return None
    if raw.isdigit() and len(raw) == 6:
        return raw.zfill(6)
    lowered = raw.lower().replace(" ", "")
    for code, name in name_map.items():
        if name and lowered in name.lower().replace(" ", ""):
            return code
    return None


def render():
    st.title("🤖 AI 智能分析")
    st.caption("LLM 驱动的多维度股票分析 — 技术面 + 资金面 + 基本面 + AI 解读")
    st.info("⚠️ 仅供研究参考，不构成投资建议；AI 解读可能与规则打分存在分歧，请多方综合判断")

    # ── API 配置（折叠） ──
    # 使用 st.session_state 持久化 API 配置，解决 password 字段不显示 value 的问题
    if "llm_config" not in st.session_state:
        # 首次加载：从 LLM_CONFIG 和 get_llm_config 读取
        cfg = get_llm_config()
        st.session_state.llm_config = {
            "provider": cfg["provider"],
            "api_key": cfg["api_key"],
            "model": cfg["model"],
            "base_url": cfg["base_url"],
        }
    else:
        # 已有 session_state 配置 → 同步回 LLM_CONFIG（防止页面切换后丢失）
        sc = st.session_state.llm_config
        set_llm_config(
            provider=sc.get("provider"),
            api_key=sc.get("api_key", ""),
            model=sc.get("model", ""),
            base_url=sc.get("base_url", ""),
        )

    with st.expander("⚙️ 数据引擎 & LLM 配置", expanded=False):
        # ── 当前配置状态 ──
        saved_key = st.session_state.llm_config.get("api_key", "")
        saved_provider = st.session_state.llm_config.get("provider", "deepseek")
        if saved_key:
            masked = saved_key[:4] + "****" + saved_key[-4:] if len(saved_key) > 8 else "****"
            st.success(f"✅ 已配置 {saved_provider} | Key: {masked}")
        else:
            st.info("💡 未配置 API Key，将使用规则引擎离线分析")

        c1, c2 = st.columns(2)
        with c1:
            provider = st.selectbox(
                "LLM 提供商",
                ["deepseek", "qwen", "openai"],
                index=["deepseek", "qwen", "openai"].index(st.session_state.llm_config["provider"]),
                format_func=lambda x: {"deepseek": "DeepSeek", "qwen": "通义千问", "openai": "OpenAI兼容"}[x],
                key="ai_provider",
            )
        with c2:
            model = st.text_input(
                "模型名称",
                value=st.session_state.llm_config["model"],
                placeholder="deepseek-chat / qwen-plus / gpt-4o-mini",
                key="ai_model",
            )

        c3, c4 = st.columns(2)
        with c3:
            api_key = st.text_input(
                "API Key（输入后覆盖已保存的key）",
                type="password",
                placeholder="sk-...（留空则保持当前配置）",
                key="ai_api_key",
            )
        with c4:
            base_url = st.text_input(
                "API Base URL（可选）",
                value=st.session_state.llm_config.get("base_url", ""),
                placeholder="留空使用默认",
                key="ai_base_url",
            )

        col_save, col_clear = st.columns([1, 1])
        with col_save:
            if st.button("💾 保存配置", key="ai_save_config", width='stretch'):
                # 更新 session_state
                if api_key:
                    st.session_state.llm_config["api_key"] = api_key
                st.session_state.llm_config["provider"] = provider
                st.session_state.llm_config["model"] = model
                if base_url:
                    st.session_state.llm_config["base_url"] = base_url
                # 同步到全局 LLM_CONFIG（供 analyze_stock 等函数读取）
                set_llm_config(
                    provider=provider,
                    api_key=api_key if api_key else None,
                    model=model if model else None,
                    base_url=base_url if base_url else None,
                )
                st.success("配置已保存 ✅")
                st.rerun()
        with col_clear:
            if st.button("🗑️ 清除 Key", key="ai_clear_key", width='stretch'):
                st.session_state.llm_config["api_key"] = ""
                set_llm_config(api_key="", persist=True)
                st.rerun()

    st.divider()

    # ── 主功能区 ──
    tab_single, tab_sentiment, tab_batch, tab_portfolio = st.tabs([
        "🔍 单股分析", "📰 舆情分析", "📋 批量分析", "🧺 组合诊断"
    ])

    name_map = get_stock_name_map()

    # ══════════════════════════════════════════
    # Tab 1: 单股分析
    # ══════════════════════════════════════════
    with tab_single:
        col_in1, col_in2, col_in3 = st.columns([3, 1, 2])
        with col_in1:
            user_input = st.text_input(
                "输入股票代码或名称",
                placeholder="如：600519 或 贵州茅台",
                key="ai_input",
            )
        with col_in2:
            do_analyze = st.button("🔬 AI 分析", width='stretch', type="primary", key="ai_go")
        with col_in3:
            extra_q = st.text_input(
                "额外问题（可选）",
                placeholder="如：现在适合买入吗？",
                key="ai_question",
            )

        if do_analyze and user_input.strip():
            code = _resolve_input(user_input.strip(), name_map)
            if not code:
                st.error(f"未找到匹配「{user_input}」的股票")
            else:
                name = name_map.get(code, "")
                with st.spinner(f"🤖 AI 正在分析 {code} {name} ..."):
                    tech = compute_full_analysis(code)
                    flow = get_fund_flow_summary(code, days=10)
                    funda = fetch_financial_indicators(code)
                    result = analyze_stock(
                        code, name,
                        tech=tech, flow=flow, funda=funda,
                        question=extra_q.strip() if extra_q.strip() else None,
                        auto_fetch=False,
                    )

                _render_single_result(result)

    # ══════════════════════════════════════════
    # Tab 2: 新闻舆情
    # ══════════════════════════════════════════
    with tab_sentiment:
        st.subheader("📰 新闻舆情分析")
        st.caption("基于东方财富个股新闻 + 中文情绪词典的舆情打分")

        sent_col1, sent_col2 = st.columns([3, 1])
        with sent_col1:
            sent_input = st.text_input(
                "输入股票代码",
                placeholder="如：600519",
                key="sent_input",
            )
        with sent_col2:
            do_sentiment = st.button("🔍 分析舆情", width='stretch', type="primary", key="sent_go")

        if do_sentiment and sent_input.strip():
            code = _resolve_input(sent_input.strip(), name_map)
            if not code:
                st.error(f"未找到「{sent_input}」")
            else:
                from data.sentiment import get_sentiment_summary
                name = name_map.get(code, "")
                with st.spinner(f"获取 {code} {name} 新闻舆情..."):
                    result = get_sentiment_summary(code, days=7)

                if result.get("error"):
                    st.warning(result["error"])
                else:
                    _render_sentiment_result(code, name, result)

                    # ── LLM 深度解读（情绪增强）──
                    st.divider()
                    st.markdown("#### 🤖 LLM 深度解读")
                    st.caption("把近期新闻/公告标题批量交给 LLM 做情绪研判，提取催化剂与风险（需配置 LLM API Key，未配置则保留规则打分）")
                    if st.button("🔮 运行 LLM 深度解读", key=f"sent_llm_{code}"):
                        from data.sentiment import fetch_stock_news
                        from data.llm_analysis import llm_sentiment_analysis
                        with st.spinner("LLM 分析新闻标题中..."):
                            news = fetch_stock_news(code)
                            titles = []
                            if not news.empty and "title" in news.columns:
                                titles = news["title"].astype(str).tolist()
                            llm_res = llm_sentiment_analysis(titles, symbol=code, name=name)
                        if llm_res is None:
                            st.info("⚠️ LLM 未配置 API Key 或调用失败，当前展示为关键词规则打分结果")
                        else:
                            _render_llm_sentiment(code, name, llm_res)

    # ══════════════════════════════════════════
    # Tab 3: 批量分析
    # ══════════════════════════════════════════
    with tab_batch:
        batch_input = st.text_area(
            "输入股票列表（每行一个，代码或名称）",
            placeholder="600519\n000858\n招商银行\n宁德时代",
            height=120,
            key="ai_batch_input",
        )
        if st.button("🔬 批量 AI 分析", width='stretch', type="primary", key="ai_batch_go"):
            lines = [l.strip() for l in batch_input.strip().split("\n") if l.strip()]
            if not lines:
                st.error("请输入至少一只股票")
            else:
                results = []
                progress = st.progress(0, "批量分析中...")
                status = st.empty()

                for i, line in enumerate(lines):
                    code = _resolve_input(line, name_map)
                    if not code:
                        results.append({"symbol": line, "name": "未匹配", "error": "无法识别"})
                        continue

                    name = name_map.get(code, "")
                    status.text(f"({i+1}/{len(lines)}) 分析 {code} {name} ...")

                    tech = compute_full_analysis(code)
                    flow = get_fund_flow_summary(code, days=10)
                    funda = fetch_financial_indicators(code)
                    r = analyze_stock(code, name, tech=tech, flow=flow, funda=funda, auto_fetch=False)
                    results.append(r)
                    progress.progress((i + 1) / len(lines))

                progress.empty()
                status.empty()
                _render_batch_results(results)

    # ══════════════════════════════════════════
    # Tab 3: 组合诊断
    # ══════════════════════════════════════════
    with tab_portfolio:
        pf_input = st.text_area(
            "输入持仓股票（每行一个）",
            placeholder="600519 贵州茅台\n000858 五粮液\n600036 招商银行",
            height=120,
            key="ai_pf_input",
        )
        if st.button("🧺 组合诊断", width='stretch', type="primary", key="ai_pf_go"):
            lines = [l.strip() for l in pf_input.strip().split("\n") if l.strip()]
            if len(lines) < 2:
                st.error("至少需要2只股票进行组合诊断")
            else:
                stocks = []
                for line in lines:
                    parts = line.split()
                    if parts:
                        code = _resolve_input(parts[0], name_map)
                        if code:
                            name = name_map.get(code, parts[1] if len(parts) > 1 else "")
                            stocks.append((code, name))

                with st.spinner(f"🤖 正在诊断 {len(stocks)} 只股票组合 ..."):
                    result = analyze_portfolio(stocks)

                _render_portfolio_result(result)


def _render_single_result(result: dict):
    """渲染单股分析结果"""
    if result.get("error"):
        st.warning(f"分析异常: {result['error']}")
        if result.get("raw"):
            with st.expander("查看原始回复"):
                st.text(result["raw"])
        return

    st.divider()

    # ── 头部：评分 + 评级 ──
    score = result.get("score", 0) or 0
    rating = result.get("rating", "未知")

    hc1, hc2, hc3 = st.columns([2, 1, 3])
    with hc1:
        st.markdown(f"## {result['name']} ({result['symbol']})")
    with hc2:
        st.metric("综合评分", f"{score:.1f}", delta=f"/10", delta_color="off")
        grade = ("bull" if rating == "强烈关注"
                 else "info" if rating == "可关注"
                 else "warn" if rating == "观察"
                 else "bear")
        badge(grade, rating)
    with hc3:
        st.markdown(f"> {result.get('summary', '')}")

    # ── 详细分析 ──
    st.divider()
    tab_t, tab_f, tab_b, tab_r = st.tabs([
        "🔧 技术面", "💰 资金面", "📊 基本面", "⚠️ 风险与建议"
    ])

    with tab_t:
        st.markdown(result.get("technical_view", "数据不足"))
        # 展示数据来源
        ds = result.get("data_sources", {})
        if ds.get("tech_available"):
            st.caption("✅ 数据来源: 本地K线数据库")

    with tab_f:
        st.markdown(result.get("fund_flow_view", "数据不足"))
        if ds.get("flow_available"):
            st.caption("✅ 数据来源: 同花顺资金流快照")

    with tab_b:
        st.markdown(result.get("fundamental_view", "数据不足"))
        if ds.get("funda_available"):
            st.caption("✅ 数据来源: 新浪财经财务摘要")

    with tab_r:
        risk = result.get("risk_warning", "")
        if risk and risk != "未发现显著风险":
            st.error(f"🚨 {risk}")
        else:
            st.success("✅ 未发现显著风险")

        levels = result.get("key_levels", {})
        if levels:
            support = levels.get("support", 0)
            resistance = levels.get("resistance", 0)
            if support and resistance:
                st.info(f"📐 关键价位 — 支撑: {support:.2f} | 阻力: {resistance:.2f}")

        st.markdown(f"**💡 操作建议:** {result.get('action_suggestion', '')}")

    # ── 原始回复 ──
    raw = result.get("raw_response", "")
    if raw and "规则引擎" not in str(raw):
        with st.expander("查看 AI 原始回复"):
            st.text(raw)
    elif raw:
        st.caption(f"ℹ️ {raw}")


def _render_batch_results(results: list):
    """渲染批量分析结果表格"""
    st.divider()
    st.subheader(f"批量分析结果 ({len(results)} 只)")

    rows = []
    for r in results:
        rows.append({
            "代码": r.get("symbol", ""),
            "名称": r.get("name", ""),
            "评分": r.get("score") or 0,
            "评级": r.get("rating", "未知"),
            "核心结论": r.get("summary", r.get("error", ""))[:60],
        })

    df = pd.DataFrame(rows)
    df = df.sort_values("评分", ascending=False).reset_index(drop=True)

    st.dataframe(
        round_df(df),
        width='stretch',
        hide_index=True,
        column_config={
            "评分": st.column_config.ProgressColumn(
                format="%.1f", min_value=0, max_value=10,
            ),
            "代码": st.column_config.TextColumn(width="small"),
            "名称": st.column_config.TextColumn(width="small"),
            "评级": st.column_config.TextColumn(width="small"),
        },
    )

    # 每只股票单行结论（去重：不再嵌套完整 4-tab 分析，避免重复计算与占屏）
    for r in results:
        if r.get("error"):
            continue
        score = r.get("score", 0) or 0
        summary = r.get("summary", "") or ""
        with st.expander(f"{r.get('rating', '')} {r['symbol']} {r['name']} — {score:.1f}分"):
            st.markdown(f"> {summary if summary else '（无文字结论，见单股分析页）'}")
            grade = ("bull" if "强烈关注" in r.get("rating", "")
                     else "info" if "可关注" in r.get("rating", "")
                     else "warn" if "观察" in r.get("rating", "")
                     else "bear")
            badge(grade, r.get("rating", ""))


def _render_portfolio_result(result: dict):
    """渲染组合诊断结果"""
    st.divider()
    st.subheader("📊 组合诊断报告")

    st.info(result.get("overall_view", ""))

    mc1, mc2 = st.columns(2)
    with mc1:
        st.metric("最佳标的", result.get("best_pick", "N/A"))
    with mc2:
        st.metric("组合均分", f"{result.get('avg_score', 0):.1f} / 10")

    stocks = result.get("stocks", [])
    if stocks:
        st.divider()
        st.subheader("📋 成分股详情")

        rows = []
        for r in stocks:
            rows.append({
                "代码": r["symbol"], "名称": r.get("name", ""),
                "评分": r["score"], "评级": r["rating"],
                "风险": (r.get("risk_warning", "") or "")[:40],
            })
        df = pd.DataFrame(rows)
        df = df.sort_values("评分", ascending=False).reset_index(drop=True)
        st.dataframe(df, width='stretch', hide_index=True)


def _render_sentiment_result(code: str, name: str, result: dict):
    """渲染舆情分析结果"""
    import plotly.graph_objects as go

    st.divider()
    st.subheader(f"📰 {code} {name} — 舆情分析")

    # 概览卡片
    sc1, sc2, sc3, sc4, sc5 = st.columns(5)
    with sc1:
        st.metric("近7日新闻", result["total_news"])
    with sc2:
        st.metric("😊 正面", result["positive_count"])
    with sc3:
        st.metric("😐 中性", result["neutral_count"])
    with sc4:
        st.metric("😟 负面", result["negative_count"])
    with sc5:
        avg = result.get("avg_score", 0)
        trend = result.get("sentiment_trend", "stable")
        trend_emoji = {"improving": "📈", "deteriorating": "📉", "stable": "➡️"}
        st.metric("情绪均分", f"{avg:.2f}", delta=trend_emoji.get(trend, ""),
                  delta_color="off", delta_arrow="off")  # emoji 已表方向，勿再着色/加箭头

    # 趋势图
    daily = result.get("daily_scores", [])
    if daily:
        dates = [d["date"] for d in daily]
        scores = [d["avg_score"] for d in daily]
        counts = [d["count"] for d in daily]

        fig = make_subplots(specs=[[{"secondary_y": True}]])
        fig.add_trace(
            go.Bar(x=dates, y=counts, name="新闻量", marker_color=CATEGORICAL[0], opacity=0.7),
            secondary_y=True,
        )
        fig.add_trace(
            go.Scatter(x=dates, y=scores, name="情绪分", mode="lines+markers",
                       line=dict(color=WARN, width=2), marker=dict(size=8)),
            secondary_y=False,
        )
        fig.add_hline(y=0, line_dash="dash", line_color=FLAT)
        fig.update_layout(
            title="近7日情绪趋势", height=350,
            hovermode="x unified", margin=dict(l=20, r=20, t=40, b=20),
        )
        fig.update_yaxes(title_text="情绪分 (-1~1)", secondary_y=False)
        fig.update_yaxes(title_text="新闻量", secondary_y=True)
        st.plotly_chart(fig, width='stretch')

    # 重大事件
    key_events = result.get("key_events", [])
    if key_events:
        st.subheader("🚨 重大事件")
        for ev in key_events[:8]:
            st.write(f"- {ev}")

    # 最正面/最负面
    tc1, tc2 = st.columns(2)
    with tc1:
        st.caption("🟢 最正面新闻")
        for t in result.get("top_positive", []):
            st.write(f"- {t[:80]}")
    with tc2:
        st.caption("🔴 最负面新闻")
        for t in result.get("top_negative", []):
            st.write(f"- {t[:80]}")


def _render_llm_sentiment(code: str, name: str, res: dict):
    """渲染 LLM 情绪解读结果"""
    overall = res.get("overall_score")
    label = res.get("overall_label", "中性")

    llm_c1, llm_c2, llm_c3 = st.columns([1, 2, 2])
    with llm_c1:
        score_str = f"{float(overall):+.2f}" if overall is not None else "N/A"
        delta = "看多" if (overall or 0) > 0.1 else ("看空" if (overall or 0) < -0.1 else "中性")
        st.metric("LLM 情绪分", score_str, delta=delta,
                  delta_color="off", delta_arrow="off",  # 文本状态("看多/看空")，无符号
                  help="-1~1，>0.1 偏多，<-0.1 偏空")
    with llm_c2:
        st.caption("**整体研判**")
        emoji = {"正面": "🟢", "负面": "🔴"}.get(str(label), "🟡")
        st.markdown(f"{emoji} **{label}**")
        cat = res.get("catalysts")
        if cat and str(cat).strip() not in ("无", "none", "None", ""):
            st.markdown(f"⚡ **催化**: {cat}")
    with llm_c3:
        risk = res.get("risks")
        if risk and str(risk).strip() not in ("无", "none", "None", ""):
            st.markdown(f"⚠️ **风险**: {risk}")
        else:
            st.caption("⚠️ 无明显风险提示")

    # 逐条关键事件
    events = res.get("key_events", [])
    if isinstance(events, list) and events:
        st.caption("**LLM 逐条解读**")
        rows = []
        for ev in events[:15]:
            if not isinstance(ev, dict):
                continue
            rows.append({
                "事件": str(ev.get("title", ""))[:60],
                "情绪分": round(float(ev.get("score", 0)), 2),
                "理由": str(ev.get("reason", ""))[:40],
            })
        if rows:
            st.dataframe(round_df(pd.DataFrame(rows)), width='stretch', hide_index=True)

    st.caption("⚠️ LLM 输出仅供研究参考，不构成投资建议；可能与规则打分存在分歧，以多方信息综合判断为准")
