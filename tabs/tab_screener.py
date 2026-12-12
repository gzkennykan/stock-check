"""Tab 智能选股 — 多维度筛选 + 值博率排名（合并原 tab8 + tab10）"""
import streamlit as st
import pandas as pd
from datetime import datetime
from data.screener import (get_combined_data, smart_screen, get_industry_list,
                           high_turnover_mask, recent_lhb_symbols)
from data.factors import compute_trend_score, compute_ambush_score
from data.signal_tracker import record_signals
from ui.components import page_header
from utils import (fmt_yuan, format_stock_display, round_df,
                   rename_strict, render_table, latest_trading_day)

# 基本面逐只 HTTP 取数较慢，不能全市场扫（5,000+ 只会卡死），限制扫描上限为 500 只。
# 取数前会先按用户选定排序列排序再截断，避免沿用代码序（沪市优先）造成系统性偏差。
FIN_SCAN_LIMIT = 500


def _render_filter_mode(combined: pd.DataFrame):
    """多维度筛选模式（原 tab8）"""
    st.caption(f"共 {len(combined)} 只股票已加载")

    with st.expander("🔍 多维度筛选条件", expanded=True):
        tab_dim1, tab_dim2, tab_dim3, tab_dim4, tab_dim5 = st.tabs([
            "📊 行情", "📈 估值", "💰 资金", "🏭 行业", "📋 基本面"
        ])

        with tab_dim1:
            c1, c2, c3, c4 = st.columns(4)
            with c1:
                market_s = st.selectbox("市场", ["全部", "上海", "深圳", "北交所"], key="sc_market")
            with c2:
                price_min_s = st.number_input("最低价", 0.0, None, 0.0, step=0.1, key="sc_pmin")
            with c3:
                price_max_s = st.number_input("最高价", 0.0, None, 0.0, step=0.1, key="sc_pmax")
            with c4:
                keyword_s = st.text_input("代码/名称", placeholder="搜索", key="sc_kw")

            c5, c6, c7 = st.columns(3)
            with c5:
                pct_min_s = st.number_input("最低涨跌幅(%)", -20.0, 20.0, -20.0, step=0.1, key="sc_pctmin")
            with c6:
                pct_max_s = st.number_input("最高涨跌幅(%)", -20.0, 20.0, 20.0, step=0.1, key="sc_pctmax")
            with c7:
                vol_min_s = st.number_input("最低成交量(手)", 0, None, 0, step=10000, key="sc_vol")

        with tab_dim2:
            vc1, vc2, vc3 = st.columns(3)
            with vc1:
                pe_min_s = st.number_input("PE ≥", 0.0, None, 0.0, step=1.0, key="sc_pemin")
                pe_max_s = st.number_input("PE ≤", 0.0, None, 0.0, step=1.0, key="sc_pemax")
            with vc2:
                pb_min_s = st.number_input("PB ≥", 0.0, None, 0.0, step=0.1, key="sc_pbmin")
                pb_max_s = st.number_input("PB ≤", 0.0, None, 0.0, step=0.1, key="sc_pbmax")
            with vc3:
                mktcap_min_s = st.number_input("总市值≥(亿)", 0.0, None, 0.0, step=1.0, key="sc_mktcap")
                turnover_min_s = st.number_input("换手率≥(%)", 0.0, None, 0.0, step=0.1, key="sc_tr")

            st.markdown("---")
            ec1, ec2 = st.columns([1, 2])
            with ec1:
                exclude_high_turnover = st.checkbox(
                    "剔除高换手 Top20%", value=False, key="sc_excl_turn",
                    help="按全市场换手率截面排名剔除最高的 20%。依据：6 年 1259 天全样本验证，"
                         "最高换手组 5 日超额 -26.5bps（量比口径 -14.4bps），控制规模/行业/"
                         "过去 5 日收益后仍成立。详见 docs/turnover_factor_6y_2026-10-18.md")
                exclude_lhb = st.checkbox(
                    "剔除近30日龙虎榜", value=True, key="sc_excl_lhb",
                    help="近 30 个自然日上过龙虎榜的股票默认剔除。依据：上榜后 5 日超额 -1.37%、"
                         "20 日 -3.80%，6/6 年全负、流动性匹配后 -1.10%。"
                         "详见 docs/lhb_event_2026-10-19.md")
            with ec2:
                if exclude_high_turnover:
                    _n_excl = int(high_turnover_mask(combined, 0.20).sum())
                    st.caption(f"已剔除 {_n_excl} 只（换手率最高 20%），"
                               f"参与筛选 {len(combined) - _n_excl} 只")
                if exclude_lhb:
                    _n_lhb = len(recent_lhb_symbols(30) & set(combined["code"]))
                    st.caption(f"龙虎榜黑名单：库内近 30 日上榜 {_n_lhb} 只（本批候选里命中数见结果下方）")

        with tab_dim3:
            cc1, cc2, cc3 = st.columns(3)
            with cc1:
                flow_min_s = st.number_input("主力净流入≥(万)", None, None, value=None, step=100, key="sc_flow")
            with cc2:
                flow_pct_min_s = st.number_input("净流入占比≥(%)", -100.0, 100.0, -100.0, step=0.1, key="sc_fpmin")
            with cc3:
                flow_pct_max_s = st.number_input("净流入占比≤(%)", -100.0, 100.0, 100.0, step=0.1, key="sc_fpmax")

        with tab_dim4:
            ind_options = get_industry_list()
            selected_inds = st.multiselect(
                "选择行业（留空=全部）", options=ind_options, default=[],
                placeholder="如：半导体、银行...", key="sc_inds")

        with tab_dim5:
            fc1, fc2, fc3 = st.columns(3)
            with fc1:
                roe_min = st.number_input("ROE ≥ (%)", 0.0, None, 0.0, step=0.5, key="sc_roe")
                gross_min = st.number_input("毛利率 ≥ (%)", 0.0, None, 0.0, step=0.5, key="sc_gm")
            with fc2:
                revg_min = st.number_input("营收增速 ≥ (%)", -100.0, None, -100.0, step=0.5, key="sc_revg")
                profitg_min = st.number_input("利润增速 ≥ (%)", -100.0, None, -100.0, step=0.5, key="sc_prog")
            with fc3:
                debt_max = st.number_input("资产负债率 ≤ (%)", 0.0, None, 0.0, step=1.0, key="sc_debt")
                netm_min = st.number_input("净利率 ≥ (%)", 0.0, None, 0.0, step=0.5, key="sc_nm")

        st.divider()
        sc1, sc2, sc3 = st.columns(3)
        with sc1:
            sort_opts = {"": "默认", "pct_change": "涨跌幅", "price": "最新价",
                         "volume": "成交量", "turnover": "成交额",
                         "main_capital": "资金净额", "pe": "市盈率", "pb": "市净率",
                         "market_cap": "总市值", "turnover_rate": "换手率"}
            sort_choice = st.selectbox("排序", list(sort_opts.keys()),
                                       format_func=lambda x: sort_opts[x], key="sc_sort")
        with sc2:
            sort_order = st.radio("方向", ["降序", "升序"], horizontal=True, key="sc_order")
        with sc3:
            top_n = st.number_input("取前N只", 0, 500, 200, step=50, help="0=全部", key="sc_topn")

    # 执行筛选
    flow_min_val = flow_min_s * 10000 if flow_min_s is not None and flow_min_s > 0 else None
    mktcap_min_val = mktcap_min_s * 10000 if mktcap_min_s > 0 else None
    result = smart_screen(
        combined,
        price_min=price_min_s if price_min_s > 0 else None,
        price_max=price_max_s if price_max_s > 0 else None,
        pct_change_min=pct_min_s if pct_min_s > -20 else None,
        pct_change_max=pct_max_s if pct_max_s < 20 else None,
        volume_min=vol_min_s if vol_min_s > 0 else None,
        market=market_s,
        pe_min=pe_min_s if pe_min_s > 0 else None,
        pe_max=pe_max_s if pe_max_s > 0 else None,
        pb_min=pb_min_s if pb_min_s > 0 else None,
        pb_max=pb_max_s if pb_max_s > 0 else None,
        mktcap_min=mktcap_min_val,
        turnover_rate_min=turnover_min_s if turnover_min_s > 0 else None,
        exclude_high_turnover=0.20 if exclude_high_turnover else None,
        main_capital_min=flow_min_val,
        net_flow_pct_min=flow_pct_min_s if flow_pct_min_s > -100 else None,
        net_flow_pct_max=flow_pct_max_s if flow_pct_max_s < 100 else None,
        industries=selected_inds if selected_inds else None,
        keyword=keyword_s.strip(),
        sort_by=sort_choice, ascending=(sort_order == "升序"),
        top_n=int(top_n) if top_n > 0 else None,
    )

    # 龙虎榜标注（先标后剔：取消勾选时能直接看到哪些票是黑名单）
    _lhb = recent_lhb_symbols(30)
    if _lhb:
        result = result.copy()
        result["lhb_30d"] = result["code"].isin(_lhb)
        _n_hit = int(result["lhb_30d"].sum())
        if exclude_lhb:
            result = result[~result["lhb_30d"]].copy()
            st.caption(f"🐯 龙虎榜黑名单剔除 {_n_hit} 只（近 30 日上榜）")

    # 基本面后筛选
    fin_active = any([roe_min > 0, gross_min > 0, revg_min > -100,
                      profitg_min > -100, debt_max > 0, netm_min > 0])
    if fin_active and not result.empty:
        from data.fundamental import fetch_financial_indicators

        # 先按用户在「排序」控件选定列排序，再截断；避免沿用代码序（沪市优先）造成系统性偏差
        if sort_choice and sort_choice in result.columns:
            result = result.sort_values(sort_choice, ascending=(sort_order == "升序"))
        elif not sort_choice:
            st.warning(
                f"⚠️ 已勾选基本面条件但未选定「排序」：将按默认顺序（代码序，偏向沪市）扫描前 "
                f"{FIN_SCAN_LIMIT} 只。建议先在上方「排序」选一列（如涨跌幅/总市值），"
                "以扫描更有针对性的标的。当前会扫描的范围即默认顺序前 "
                f"{min(len(result), FIN_SCAN_LIMIT)} 只。")

        total = len(result)
        # 截断必须可见：命中数超过扫描上限时明确告知，并提示先收窄
        if total > FIN_SCAN_LIMIT:
            st.warning(
                f"⚠️ 基本面条件命中 {total} 只，已扫描前 {FIN_SCAN_LIMIT} / 共 {total} 只。"
                "请先用行情/估值/资金条件收窄范围，否则未扫描的标的不会被纳入结果。")

        scan = result.head(FIN_SCAN_LIMIT)
        fin_rows = []
        failed = 0
        prog = st.progress(0.0)
        with st.spinner("获取基本面数据..."):
            for i, (_, row) in enumerate(scan.iterrows(), 1):
                code = str(row.get("code", ""))
                if not code:
                    continue
                fdata = fetch_financial_indicators(code)
                if fdata:
                    fdata["_match_code"] = code
                    fin_rows.append(fdata)
                else:
                    # 取数失败（网络/无数据）单独计数，避免静默丢失
                    failed += 1
                prog.progress(i / len(scan), text=f"获取基本面数据 {i}/{len(scan)}")
        prog.empty()

        if fin_rows:
            # 上方 fdata["_match_code"] = code 逐行写入 → 必需（丢它会直接毁掉 merge）。
            fin_df = rename_strict(pd.DataFrame(fin_rows), {"_match_code": "code"},
                                   where="tabs/tab_screener.py:基本面合并")
            # fetch_financial_indicators 的 API 路径会附带 name 键，
            # 与 result 本身的 name 列冲突产生 name_x/name_y，这里丢弃 fin_df 的 name
            if "name" in fin_df.columns:
                fin_df = fin_df.drop(columns=["name"])
            result = result.merge(fin_df, on="code", how="inner")
            if roe_min > 0 and "roe" in result.columns:
                result = result[result["roe"] >= roe_min]
            if gross_min > 0 and "gross_margin" in result.columns:
                result = result[result["gross_margin"] >= gross_min]
            if revg_min > -100 and "revenue_yoy" in result.columns:
                result = result[result["revenue_yoy"] >= revg_min]
            if profitg_min > -100 and "profit_yoy" in result.columns:
                result = result[result["profit_yoy"] >= profitg_min]
            if debt_max > 0 and "debt_ratio" in result.columns:
                result = result[result["debt_ratio"] <= debt_max]
            if netm_min > 0 and "net_margin" in result.columns:
                result = result[result["net_margin"] >= netm_min]
            # 区分「取数失败被排除」与「不满足阈值」：failed 是前者，len(result) 是过阈值者
            if failed:
                st.caption(
                    f"ℹ️ 基本面扫描 {len(scan)} 只：{len(result)} 只满足阈值条件进入结果；"
                    f"其中 {failed} 只因基本面数据缺失/取数失败被排除（属取数失败，非不满足阈值）。")
        elif failed:
            st.caption(
                f"ℹ️ 基本面扫描 {len(scan)} 只：{failed} 只均因基本面数据缺失/取数失败而无有效数据，结果为空。")

    st.subheader(f"筛选结果 ({len(result)} 只)")
    _render_result_table(result)


def _render_score_mode(combined: pd.DataFrame, kind: str):
    """顺势榜 / 埋伏榜共用渲染（参数化，避免复制粘贴）。

    kind="trend"  → 🚀 顺势榜（compute_trend_score）
    kind="ambush" → 🪤 埋伏榜（compute_ambush_score）
    两榜共用同一张表的渲染逻辑，仅评分列、来源、构成 caption、榜名不同。
    """
    is_trend = (kind == "trend")
    score_col = "trend_score" if is_trend else "ambush_score"
    source = "screener_trend" if is_trend else "screener_ambush"
    score_label = "顺势分" if is_trend else "埋伏分"
    if is_trend:
        comp_caption = ("💡 顺势分构成：涨幅动量(22%) + 资金流入强度(18%) + 主力净流入(15%) "
                        "+ 净流入占比(15%) + 换手活跃(15%) + 日内位置(15%) —— 奖励已在走强、资金在追")
    else:
        comp_caption = ("💡 埋伏分构成：温和涨幅(25%) + 缩量(20%) + 低位置(20%) + 低PE(15%) "
                        "+ 低PB(10%) + 质量健康(10%) —— 奖励尚未启动、位置低、缩量、便宜")

    col_v1, col_v2, col_v3 = st.columns([2, 2, 2])
    with col_v1:
        v_market = st.selectbox("市场板块", ["全部", "上海", "深圳", "北交所"], key=f"sc_{kind}_market")
    with col_v2:
        v_topn = st.selectbox("显示数量", [30, 50, 100, 200], index=1, key=f"sc_{kind}_topn")
    with col_v3:
        if st.button("🔄 刷新", width='stretch', key=f"sc_{kind}_refresh"):
            st.cache_data.clear()

    v_search = st.text_input("🔍 搜索代码/名称", key=f"sc_{kind}_search", placeholder="输入代码或名称过滤...")

    base = combined.copy()
    if "name" in base.columns:
        base = base[~base["name"].astype(str).str.contains("ST|退")]

    neu_on = st.checkbox(
        "⚖️ 行业 + 市值中性化（推荐，默认开启）", value=True, key=f"sc_{kind}_neu",
        help="扣掉「行业平均 + 市值趋势」之后再看个股：避免把「这个行业今天整体强」或"
             "「大市值天然占优」误当成个股强。取消勾选则改用未中性化的原始分排序。")

    # 一次调用同时拿到原始分与最终分：return_components 额外暴露各档贡献、
    # *_raw（各档加总）与 _neutralized（本次实际生效的中性化项，防止「以为开了其实没开」）
    with st.spinner("计算评分..."):
        comp = (compute_trend_score(base, return_components=True, neutralize=neu_on)
                if is_trend
                else compute_ambush_score(base, return_components=True, neutralize=neu_on))
    base[score_col] = comp[score_col]
    raw = comp[f"{score_col}_raw"]

    # 分布用**原始分**展示：中性分是残差的百分位重排，分布恒为均匀（P50 必是 50），
    # 拿它看「区分度」等于什么都没看；原始分才反映这个分本身铺不铺得开。
    dist = raw.describe(percentiles=[.25, .5, .75, .9])
    st.caption(
        f"📊 当期全市场{score_label}原始分分布：均值 {raw.mean():.1f} | "
        f"P25 {dist['25%']:.1f} | P50 {dist['50%']:.1f} | P75 {dist['75%']:.1f} | "
        f"P90 {dist['90%']:.1f} | 最大 {raw.max():.1f}（满分 100，用满量程）")
    if neu_on:
        _note = str(comp["_neutralized"].iloc[0]) if "_neutralized" in comp.columns else ""
        st.caption(
            f"⚖️ 榜单排序用**中性分**（{_note}）。中性分 = 扣掉行业与市值后的残差分位，"
            "属相对分（P50 恒为 50）；上方分布展示的是原始分，用于判断该分本身的区分度。")

    data = base
    if v_market == "上海":
        data = data[data["code"].str.startswith("6")]
    elif v_market == "深圳":
        data = data[data["code"].str.startswith(("0", "3"))]
    elif v_market == "北交所":
        data = data[data["code"].str.startswith(("8", "4", "9"))]

    data = data.sort_values(score_col, ascending=False)

    if v_search:
        kw = v_search.lower()
        data = data[data["code"].astype(str).str.contains(kw) |
                    data["name"].astype(str).str.lower().str.contains(kw)]

    v_top = data.head(int(v_topn))
    st.subheader(f"{'🚀 顺势榜' if is_trend else '🪤 埋伏榜'} TOP {len(v_top)}")

    display = v_top.copy()
    show_cols = ["code", "name", "price", "pct_change", score_col,
                 "main_capital", "turnover_rate", "pe", "industry"]
    show_cols = [c for c in show_cols if c in display.columns]
    display = display[show_cols]

    display[score_col] = display[score_col].round(0).astype(int)
    if "main_capital" in display.columns:
        display["资金净额"] = display["main_capital"].apply(lambda x: fmt_yuan(x, signed=True))

    display = format_stock_display(
        display, extra_rename={score_col: score_label, "pe": "PE(市盈率)"},
        drop_after=["main_capital"])

    render_table(display, pct_cols=["涨跌幅(%)"], percent_cols=["换手率(%)"],
                 num_cols=["最新价", "PE(市盈率)"], progress_cols=[score_label],
                 color_sign=True)

    st.caption(comp_caption)

    if st.button(f"📝 记录当前 {len(v_top)} 条信号（用于后验证）",
                 key=f"sc_record_{kind}", width='stretch'):
        # 记录的就是榜单上显示的这些（不再硬编码 30 悄悄截断用户选看的范围）
        n = record_signals(v_top, source=source, top_n=None, score_col=score_col)
        st.success(f"已记录 {n} 条信号（来源={source}），可在「信号验证」页查看 T+N 后表现")


def _render_result_table(result: pd.DataFrame):
    """渲染筛选结果表格"""
    if result.empty:
        st.info("没有符合条件的股票，请放宽筛选条件")
        return

    display = result.copy()
    cols_show = ["code", "name", "price", "pct_change",
                 "pe", "pb", "market_cap", "turnover_rate", "lhb_30d",
                 "volume", "turnover", "main_capital",
                 "capital_inflow", "capital_outflow", "industry"]
    extra_fin = ["roe", "gross_margin", "net_margin", "revenue_yoy", "profit_yoy", "debt_ratio"]
    for efc in extra_fin:
        if efc in display.columns: cols_show.append(efc)
    cols_show = [c for c in cols_show if c in display.columns]
    display = display[cols_show]

    if "main_capital" in display.columns:
        display["资金净额"] = display["main_capital"].apply(lambda x: fmt_yuan(x, signed=True))
    if "capital_inflow" in display.columns:
        display["流入资金"] = display["capital_inflow"].apply(fmt_yuan)
    if "capital_outflow" in display.columns:
        display["流出资金"] = display["capital_outflow"].apply(fmt_yuan)
    if "market_cap" in display.columns:
        display["总市值(亿)"] = display["market_cap"].apply(
            lambda x: f"{x/10000:.1f}" if pd.notna(x) and x > 0 else "-")

    fin_labels = [("roe", "ROE(%)"), ("gross_margin", "毛利率(%)"),
                  ("net_margin", "净利率(%)"), ("revenue_yoy", "营收增速(%)"),
                  ("profit_yoy", "利润增速(%)"), ("debt_ratio", "负债率(%)")]
    for fcol, flabel in fin_labels:
        if fcol in display.columns:
            display[flabel] = display[fcol].apply(lambda x: f"{x:.1f}%" if pd.notna(x) else "N/A")

    display = format_stock_display(display, extra_rename={"pe": "PE(市盈率)", "pb": "PB(市净率)"})
    if "lhb_30d" in display.columns:
        # 先转成中文再落地，避免布尔列在 render_table 里显示成 True/False
        display["龙虎榜"] = display["lhb_30d"].map(lambda v: "🐯是" if bool(v) else "")
        display = display.drop(columns=["lhb_30d"])
    drop = ["main_capital", "capital_inflow", "capital_outflow", "总市值",
            "roe", "gross_margin", "net_margin", "revenue_yoy", "profit_yoy", "debt_ratio"]
    display = display[[c for c in display.columns if c not in drop]]

    render_table(display, pct_cols=["涨跌幅(%)"], percent_cols=["换手率(%)"],
                 num_cols=["最新价"], color_sign=True)

    st.caption("⚠️ 样本仅含当前仍在交易的股票，未纳入已退市股票（幸存者偏差），历史收益可能系统性高估。")

    csv_data = result.to_csv(index=False).encode("utf-8-sig")
    st.download_button("📥 导出 CSV", data=csv_data,
        file_name=f"screener_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv", mime="text/csv")

    if st.button("📝 记录信号（用于后验证）", key="sc_record_signal", width='stretch'):
        n = record_signals(result, source="screener", top_n=30)
        st.success(f"已记录 {n} 条信号，可在「信号验证」页查看 T+N 后表现")


def _render_factor_mode():
    """多因子综合评分排名（动量/波动率/量能/趋势/回撤）"""
    from data.factors import compute_composite_ranking
    from data.database import get_stock_name_map

    st.subheader("📊 多因子综合排名")
    st.caption("动量(30%) + 波动率(15%) + 成交量(20%) + 趋势(20%) + 回撤(15%)，基于全市场历史 K 线综合评分")

    topn = st.selectbox("显示数量", [30, 50, 100, 200], index=1, key="fm_topn")

    with st.spinner("计算全市场多因子排名（首次约10秒，其后秒级）..."):
        ranking = compute_composite_ranking()

    if ranking.empty:
        st.warning("计算失败或数据不足")
        return

    names = get_stock_name_map()
    show = ranking.head(int(topn)).copy()
    show["名称"] = show["symbol"].map(names).fillna("")
    # compute_composite_ranking 只保证 symbol/rank/composite；其余因子列条件出现。
    show = rename_strict(show, {
        "symbol": "代码", "rank": "排名", "composite": "综合分",
        "mom_score": "动量分", "mom_20d": "20日动量%",
        "vol_score": "波动率分", "trend_score": "趋势分",
        "dd_score": "回撤分", "max_dd_60d": "60日回撤%",
    }, where="tabs/tab_screener.py:多因子排名表",
       optional={"mom_score", "mom_20d", "vol_score", "trend_score",
                 "dd_score", "max_dd_60d"})
    cols = [c for c in ["代码", "名称", "排名", "综合分", "动量分", "20日动量%",
                        "波动率分", "趋势分", "回撤分", "60日回撤%"] if c in show.columns]
    render_table(round_df(show[cols]), progress_cols=["综合分"])

    if st.button("📝 记录 TOP 信号（用于后验证）", key="fm_record_signal", width='stretch'):
        # 🔴 这里是「写信号记录」入口：symbol/composite 静默丢失会把脏数据写进
        #    signal_records（比崩溃更坏）→ 必须 strict。
        rec = rename_strict(ranking.head(30), {"symbol": "code", "composite": "score"},
                            where="tabs/tab_screener.py:记录TOP信号")
        n = record_signals(rec, source="factor", top_n=30, score_col="score")
        st.success(f"已记录 {n} 条信号，可在「信号验证」页查看 T+N 后表现")


@st.cache_data(ttl=1800, show_spinner=False)
def _daily_picks_cached(top: int, use_lhb: bool, use_vr: bool) -> pd.DataFrame:
    """缓存包装：清单计算要载入 6 年日线（约 1~2 分钟），不能每次 rerun 都跑。"""
    from tools.daily_picks import build_list
    return build_list(top=top, use_lhb=use_lhb, use_vr=use_vr, verbose=False)


def _render_picks_mode():
    """每日候选（P1）：与组合回测同源打分 + 四条已验证过滤。"""
    st.subheader("📋 每日候选")
    st.caption(
        "**信号与打分**与组合回测同源：前一日涨≥3% 且当日缩量回踩（`PRESETS['allowup']`），"
        "排序用 `z(前日涨幅) − z(量比)`。已剔除：ST/退、20 日均成交额<1 亿、"
        "量比当日分位>80%、近 30 日上过龙虎榜。"
    )
    st.caption(
        "⚠️ **过滤器层不同源**：回测 universe 用 2,000 万门槛，本页在其上再叠 1 亿容量门槛，"
        "所以候选数会明显少于「批量建仓池」（`python -m tools.gen_daily_orders`）。"
        "两者不是同一份清单的两种排序，邮件里引用的 alpha 来自 2,000 万 universe，不适用于本页子集。"
    )

    c1, c2, c3 = st.columns([1, 1, 2])
    with c1:
        top = st.selectbox("数量", [10, 20, 30, 50], index=1, key="pk_top")
    with c2:
        use_lhb = st.checkbox("剔除龙虎榜", value=True, key="pk_lhb")
        use_vr = st.checkbox("剔除高量比", value=True, key="pk_vr")
    with c3:
        st.caption("⚠️ 首次生成约需 1~2 分钟（载入 6 年日线）；结果缓存 30 分钟，"
                   "同一交易日内重复点不会重算。")

    if st.button("🚀 生成今日候选", type="primary", width="stretch", key="pk_run"):
        with st.spinner("载入日线 + 计算信号（约 1~2 分钟）..."):
            try:
                st.session_state.pk_df = _daily_picks_cached(
                    int(top), bool(use_lhb), bool(use_vr))
            except Exception as e:                       # 库被独占/数据缺失要显式说
                st.error(f"生成失败：{e}")
                return

    df = st.session_state.get("pk_df")
    if df is None or len(df) == 0:
        st.info("👆 点击「生成今日候选」（不点不会跑，避免每次刷新都等两分钟）")
        return

    show = rename_strict(df, {
        "code": "代码", "name": "名称", "industry": "行业", "close": "收盘",
        "ret20": "20日涨幅", "dist_ma20": "距MA20", "vr_pct": "量比分位",
        "vol20": "20日波动", "amt20": "日均成交额(亿)", "lhb": "龙虎榜30日",
        "score": "综合分",
    }, where="tabs/tab_screener.py:每日候选")

    show["20日涨幅"] = show["20日涨幅"] * 100
    show["距MA20"] = show["距MA20"] * 100
    show["量比分位"] = show["量比分位"] * 100
    show["20日波动"] = show["20日波动"] * 100
    show["日均成交额(亿)"] = show["日均成交额(亿)"] / 1e8
    show["龙虎榜30日"] = show["龙虎榜30日"].map({True: "是", False: ""})

    render_table(round_df(show),
                 pct_cols=["20日涨幅", "距MA20"], color_sign=True,
                 percent_cols=["量比分位", "20日波动"],
                 money_cols=["日均成交额(亿)"], num_cols=["收盘", "综合分"])

    st.caption("⚠️ 清单只做候选，不含仓位建议；历史上该策略单笔 alpha 仅 +0.07%，"
               "且按窗口聚类后不显著（见 docs/）。")

    st.download_button("📥 导出 CSV",
                       data=df.to_csv(index=False).encode("utf-8-sig"),
                       file_name=f"daily_picks_{datetime.now().strftime('%Y%m%d_%H%M')}.csv",
                       mime="text/csv", key="pk_dl")


def render():
    page_header("智能选股", "多维度筛选 + 值博率排名 — 统一选股工具",
                asof=f"数据截止 {latest_trading_day().strftime('%Y-%m-%d')}")

    # 模式切换
    mode = st.radio("模式", ["🔍 多维度筛选", "🚀 顺势榜", "🪤 埋伏榜", "📊 多因子综合", "📋 每日候选"],
                    horizontal=True, key="sc_mode")

    if "每日候选" in mode:
        # 不依赖 sc_combined（自己从库里算），放在数据加载门禁之前
        _render_picks_mode()
        return

    if "多因子" in mode:
        _render_factor_mode()
        return

    # 数据加载
    if "sc_combined" not in st.session_state:
        st.session_state.sc_combined = None

    if st.button("🔄 加载/刷新数据", width='stretch', key="sc_load"):
        st.cache_data.clear()
        with st.spinner("加载全市场数据..."):
            try:
                st.session_state.sc_combined = get_combined_data(force_refresh=True)
                st.success(f"已加载 {len(st.session_state.sc_combined)} 只股票")
            except Exception as e:
                st.error(f"加载失败: {e}")
                return

    combined = st.session_state.sc_combined
    if combined is None or combined.empty:
        st.info("👆 点击加载数据开始")
        return

    st.divider()

    if "顺势榜" in mode:
        _render_score_mode(combined, "trend")
    elif "埋伏榜" in mode:
        _render_score_mode(combined, "ambush")
    else:
        _render_filter_mode(combined)
