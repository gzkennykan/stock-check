"""Tab 选股工作流 — 8 步闭环选股 SOP"""
import streamlit as st
import pandas as pd

from data.zt_pool import get_zt_pool, get_zt_summary
from data.screener import get_fund_flow_data, get_stock_list
from data.anomaly import run_all_anomalies
from data.candlestick import (
    scan_all_candlestick_patterns, scan_extended_patterns, scan_pandas_ta_patterns,
)
from data.patterns import run_all_patterns
from data.factors import compute_composite_ranking
from data.industry_db import compute_industry_momentum
from data.database import get_stock_name_map
from utils import fmt_yuan, round_df, rename_strict, rename_tolerant, render_table
from ui.components import badge, diagnosis_section, conclusion_card, stepper, resolve_page


_VALID_STOCK_CODES: set = None  # lazy cache


def _get_valid_stock_codes() -> set:
    """返回真实A股个股代码白名单（排除指数/ETF/债券等非股票标的）"""
    global _VALID_STOCK_CODES
    if _VALID_STOCK_CODES is not None:
        return _VALID_STOCK_CODES

    try:
        df = get_stock_list()
        if not df.empty and "code" in df.columns:
            _VALID_STOCK_CODES = set(df["code"].astype(str).str.zfill(6))
        else:
            _VALID_STOCK_CODES = set()
    except Exception:
        _VALID_STOCK_CODES = set()
    return _VALID_STOCK_CODES


def _filter_valid_codes(codes: set) -> set:
    """只保留真实个股代码，剔除指数/ETF/债券"""
    valid = _get_valid_stock_codes()
    if not valid:
        return codes  # 如果白名单为空，保留全部（宁可多显示不要漏掉）
    return {c for c in codes if str(c).zfill(6) in valid}


_NAME_TO_CODE: dict = None  # lazy reverse lookup cache


def _get_name_to_code() -> dict:
    """构建 名称→代码 反向映射（小写key用于模糊匹配）"""
    global _NAME_TO_CODE
    if _NAME_TO_CODE is not None:
        return _NAME_TO_CODE
    name_map = get_stock_name_map()
    _NAME_TO_CODE = {}
    for code, name in name_map.items():
        if name:
            lowered = name.lower().replace(" ", "")
            _NAME_TO_CODE.setdefault(lowered, []).append(code)
    return _NAME_TO_CODE


def _resolve_code(raw: str) -> str | None:
    """
    智能解析用户输入：纯数字6位 → 代码；其他 → 按名称模糊搜索。
    返回单个6位代码，或 None 表示未匹配。
    多个匹配时通过 st.warning 提示，返回第一个。
    """
    raw = raw.strip()
    # 纯数字 → 代码
    if raw.isdigit() and len(raw) == 6:
        return raw.zfill(6)

    # 否则按名称搜索
    name_to_code = _get_name_to_code()
    if not name_to_code:
        return None

    lowered = raw.lower().replace(" ", "")
    # 精确匹配
    if lowered in name_to_code:
        codes = name_to_code[lowered]
        if len(codes) == 1:
            return codes[0]
        st.warning(f"「{raw}」匹配多只: {', '.join(codes)}，默认选 {codes[0]}")
        return codes[0]

    # 模糊匹配：用户输入是名称的子串
    matches = []
    for name_key, codes in name_to_code.items():
        if lowered in name_key:
            matches.extend(codes)
    if not matches:
        # 反向模糊：部分字匹配
        for name_key, codes in name_to_code.items():
            if any(char in name_key for char in lowered):
                matches.extend(codes)

    unique = list(dict.fromkeys(matches))  # 去重保序
    if not unique:
        return None
    if len(unique) > 1:
        name_map = get_stock_name_map()
        hint = ", ".join(f"{c}({name_map.get(c, '')})" for c in unique[:10])
        st.warning(f"「{raw}」匹配 {len(unique)} 只: {hint}，默认选 {unique[0]}")
    return unique[0]


def _fmt_time(t):
    if pd.isna(t):
        return "-"
    s = str(t).strip()
    if len(s) >= 6:
        return f"{s[:2]}:{s[2:4]}:{s[4:6]}"
    if len(s) >= 4:
        return f"{s[:2]}:{s[2:4]}"
    return s


def _is_early_seal(t):
    """判断封板时间是否在 10:00 前"""
    try:
        s = str(t).strip()
        if len(s) >= 4:
            hh, mm = int(s[:2]), int(s[2:4])
            return hh < 10 or (hh == 10 and mm == 0 and len(s) < 6)
    except (ValueError, TypeError):
        pass
    return False


def _run_step1():
    """Step 1: 涨停板初筛"""
    zt_df = get_zt_pool(force_refresh=True)
    zt_summary = get_zt_summary(force_refresh=True)
    if "first_zt_time" in zt_df.columns:
        zt_df["_early"] = zt_df["first_zt_time"].apply(_is_early_seal)
        zt_df["_seal"] = zt_df.get("seal_fund_val", 0).fillna(0)
        early_zt = zt_df[(zt_df["_early"]) & (zt_df["_seal"] > 0)]
        early_zt = early_zt.sort_values("_seal", ascending=False)
    else:
        early_zt = zt_df.copy()
    st.session_state.wf_zt = early_zt
    st.session_state.wf_zt_codes = set(str(c).zfill(6) for c in early_zt["code"].values)
    for c in early_zt["code"].head(30).values:
        st.session_state.wf_candidates.add(str(c).zfill(6))
    return f"涨停 {len(zt_df)} 只，早封板 {len(early_zt)} 只"


def _run_step2():
    """Step 2: 资金流确认"""
    ff = get_fund_flow_data()
    if ff.empty:
        return "资金流数据为空"
    ff = ff[~ff["name"].astype(str).str.contains("ST|退")]
    ff_top20 = ff.sort_values("main_capital", ascending=False).head(20)
    st.session_state.wf_ff_top20 = ff_top20
    zt_codes = set(str(c).zfill(6) for c in st.session_state.get("wf_candidates", set()))
    ff_top20_codes = set(str(c).zfill(6) for c in ff_top20["code"])
    overlap = zt_codes & ff_top20_codes
    st.session_state.wf_overlap_ff = overlap
    return f"涨停池 ∩ 资金TOP20: {len(overlap)} 只重叠"


def _run_step3():
    """Step 3: 异动检测"""
    anomalies = run_all_anomalies()
    st.session_state.wf_anomalies = anomalies
    anom_codes = set()
    for k, v in anomalies.items():
        if isinstance(v, pd.DataFrame) and "symbol" in v.columns:
            for c in v["symbol"].values:
                anom_codes.add(str(c).zfill(6))
    st.session_state.wf_anom_codes = anom_codes
    total = sum(len(v) if isinstance(v, pd.DataFrame) else 0 for v in anomalies.values())
    return f"发现 {total} 条异动信号"


def _run_step4():
    """Step 4: K线形态（原生8 + 自研16 + TA-Lib 30+，共约 50 种，按 signal 列判断看涨）"""
    patterns = {}
    try:
        patterns.update(scan_all_candlestick_patterns())   # 8 种原生（SQL）
    except Exception:
        pass
    try:
        patterns.update(scan_extended_patterns())          # 16 种自研扩展
    except Exception:
        pass
    # TA-Lib 扩展（未装 pandas_ta/TA-Lib 时返回空或 {"_error": ...}，自动降级）
    ta = scan_pandas_ta_patterns()
    if isinstance(ta, dict) and "_error" not in ta:
        patterns.update(ta)
    st.session_state.wf_patterns = patterns
    bullish_count = 0
    # 看涨形态的股票代码加入候选池
    for name, df in patterns.items():
        if not isinstance(df, pd.DataFrame) or df.empty:
            continue
        if "signal" in df.columns:
            pos = df[df["signal"] > 0]
            if pos.empty:
                continue
            bullish_count += 1
            for c in pos["symbol"].head(20).values:
                st.session_state.wf_candidates.add(str(c).zfill(6))
        else:
            # 无 signal 列的旧格式：按形态名兜底
            if not any(b in name for b in ["Bullish", "Hammer", "Morning", "Soldiers"]):
                continue
            bullish_count += 1
            for c in df.get("symbol", pd.Series()).head(20).values:
                st.session_state.wf_candidates.add(str(c).zfill(6))
    return f"发现 {bullish_count} 种看涨形态"


def _run_step5():
    """Step 5: 技术形态确认"""
    pats = run_all_patterns()
    st.session_state.wf_tech_patterns = pats
    # 金叉+放量突破的股票代码加入候选池
    for name, df in pats.items():
        if isinstance(df, pd.DataFrame) and not df.empty:
            if any(kw in name for kw in ["金叉", "突破", "volume_breakout"]):
                for c in df.get("symbol", pd.Series()).head(20).values:
                    st.session_state.wf_candidates.add(str(c).zfill(6))
    total = sum(len(v) if isinstance(v, pd.DataFrame) else 0 for v in pats.values())
    return f"发现 {total} 条技术信号"


def _run_step6():
    """Step 6: 多因子排名"""
    ranking = compute_composite_ranking()
    if ranking.empty:
        return "多因子排名数据为空"
    top_n = max(20, len(ranking) // 100)
    top = ranking.head(top_n)
    st.session_state.wf_ranking = top
    for c in top["symbol"].head(top_n).values:
        st.session_state.wf_candidates.add(str(c).zfill(6))
    return f"TOP {top_n} 只 (前1%)"


def _run_step7():
    """Step 7: 行业轮动"""
    momentum = compute_industry_momentum()
    st.session_state.wf_industry_momentum = momentum
    if not momentum.empty:
        top_inds = momentum.head(3)
        return f"动量最强: {', '.join(top_inds['industry'].head(3).values)}"
    return "行业动量数据为空"


_STEPS = [
    ("🔍 涨停板初筛", _run_step1),
    ("💰 资金流确认", _run_step2),
    ("⚡ 异动检测", _run_step3),
    ("🕯️ K线形态", _run_step4),
    ("📐 技术确认", _run_step5),
    ("🎯 多因子排名", _run_step6),
    ("🔄 行业轮动", _run_step7),
]


def _goto_diagnosis(code: str) -> None:
    """单股跳转到量化工具箱·个股诊断并自动触发诊断。"""
    st.session_state["symbol"] = code
    st.session_state["run_diag"] = True
    # "advanced" 是函数式 st.Page，无 script_path：st.switch_page(str) 必抛异常，
    # 故必须先取回 StreamlitPage 对象再切换。
    page = resolve_page("advanced")
    if page is not None:
        st.switch_page(page)
        return
    # 取不到页对象时明确告知，而不是静默重跑（避免掩盖真实错误）
    st.warning("页面注册表未就绪，请从左侧导航进入「量化工具箱」")


def render():
    st.title("📋 选股工作流")
    st.caption("8 步闭环选股 — 涨停板 → 资金确认 → 异动 → K线形态 → 技术确认 → 多因子 → 行业 → 回测诊断")

    # 候选池（跨步骤共享）
    if "wf_candidates" not in st.session_state:
        st.session_state.wf_candidates = set()
    if "wf_auto_status" not in st.session_state:
        st.session_state.wf_auto_status = {}

    # ── 单股快速诊断 ──
    diag_col1, diag_col2, diag_col3 = st.columns([3, 1, 3])
    with diag_col1:
        quick_input = st.text_input(
            "🔍 输入股票代码或名称快速诊断",
            placeholder="如：600519 或 贵州茅台",
            key="wf_quick_code",
            label_visibility="collapsed",
        )
    with diag_col2:
        if st.button("🔬 诊断", width='stretch', key="wf_quick_diag_btn"):
            raw = quick_input.strip() if quick_input else ""
            if not raw:
                st.error("请输入股票代码或名称")
            else:
                code = _resolve_code(raw)
                if code:
                    st.session_state.wf_quick_diag_code = code
                    st.session_state.wf_quick_diag_trigger = True
                else:
                    st.error(f"未找到匹配「{raw}」的股票")
    with diag_col3:
        if st.session_state.get("wf_quick_diag_trigger") and st.session_state.get("wf_quick_diag_code"):
            st.caption(f"✅ 上次诊断: {st.session_state.wf_quick_diag_code}")

    # 单股诊断结果
    if st.session_state.get("wf_quick_diag_trigger"):
        code = st.session_state.get("wf_quick_diag_code", "")
        if code:
            name_map = get_stock_name_map()
            with st.spinner(f"正在诊断 {code} {name_map.get(code, '')} ..."):
                _run_deep_diagnostics([code], name_map)
            st.session_state.wf_quick_diag_trigger = False

    if st.session_state.get("wf_quick_diag_trigger") or st.session_state.get("wf_quick_diag_code"):
        st.divider()

    # ── 一键选股按钮 ──
    btn_col1, btn_col2 = st.columns([2, 5])
    with btn_col1:
        if st.button("🚀 一键自动选股", width='stretch', type="primary", key="wf_auto"):
            st.cache_data.clear()
            st.session_state.wf_auto_status = {}
            st.session_state.wf_candidates = set()
            st.session_state._deep_diag_done = False
            progress = st.progress(0, "开始自动选股...")
            status_text = st.empty()
            for i, (step_name, step_fn) in enumerate(_STEPS):
                status_text.text(f"正在执行: {step_name} ...")
                try:
                    msg = step_fn()
                    st.session_state.wf_auto_status[step_name] = f"✅ {msg}"
                except Exception as e:
                    st.session_state.wf_auto_status[step_name] = f"❌ 失败: {str(e)[:50]}"
                progress.progress((i + 1) / len(_STEPS))
            progress.empty()
            # 剔除指数/ETF/债券等非股票标的
            st.session_state.wf_candidates = _filter_valid_codes(st.session_state.wf_candidates)
            status_text.text("✅ 一键选股完成！")
    with btn_col2:
        if st.session_state.wf_auto_status:
            st.caption("  |  ".join(
                f"{v}" for v in list(st.session_state.wf_auto_status.values())[-3:]
            ))

    # ── 闭环进度条（一键选股后汇总 7 步状态） ──
    if st.session_state.wf_auto_status:
        _steps_meta = []
        for _name, _ in _STEPS:
            _s = st.session_state.wf_auto_status.get(_name, "")
            _ok = None if not _s else ("✅" in _s)
            _note = _s.replace("✅", "").replace("❌ 失败:", "").strip()
            _steps_meta.append({"label": _name, "ok": _ok, "note": _note})
        stepper(_steps_meta)

    st.divider()

    # ══════════════════════════════════════════
    # Step 1: 涨停板初筛
    # ══════════════════════════════════════════
    with st.expander("🔍 第1步：涨停板初筛", expanded=not bool(st.session_state.wf_auto_status)):
        c1, c2 = st.columns([2, 3])
        with c1:
            if st.button("🔄 拉取涨停板", key="wf_step1"):
                try:
                    st.cache_data.clear()
                    msg = _run_step1()
                    st.success(msg)
                except Exception as e:
                    st.error(f"获取涨停板失败: {e}")
        with c2:
            s1 = st.session_state.wf_auto_status.get("🔍 涨停板初筛", "")
            if s1:
                st.success(s1) if "✅" in s1 else st.error(s1)

        zt_data = st.session_state.get("wf_zt")
        if zt_data is not None and not zt_data.empty:
            show = zt_data[["code", "name", "price", "pct_change", "first_zt_time",
                             "seal_fund_val", "break_count", "industry"]].head(20).copy()
            show["封板时间"] = show["first_zt_time"].apply(_fmt_time)
            show["封单(万)"] = show["seal_fund_val"].apply(lambda x: f"{x:,.0f}" if pd.notna(x) else "-")
            # 上方用直接列索引 ``zt_data[[...]]`` 取件 → 这 6 个键必然存在，全部必需。
            show = rename_strict(show, {
                "code": "代码", "name": "名称", "price": "最新价",
                "pct_change": "涨跌幅(%)", "break_count": "炸板",
                "industry": "行业",
            }, where="tabs/tab_workflow.py:第1步涨停板")
            render_table(
                round_df(show[[c for c in ["代码", "名称", "最新价", "涨跌幅(%)",
                                "封板时间", "封单(万)", "炸板", "行业"] if c in show.columns]]),
                pct_cols=["涨跌幅(%)"], num_cols=["最新价"], color_sign=True)
            st.caption(f"✅ {len(st.session_state.wf_candidates)} 只进入候选池")
        else:
            st.info("👆 点击「拉取涨停板」开始")

    # ══════════════════════════════════════════
    # Step 2: 资金流确认
    # ══════════════════════════════════════════
    with st.expander("💰 第2步：资金流确认", expanded=False):
        c2a, c2b = st.columns([2, 3])
        with c2a:
            if st.button("🔄 加载资金排名 TOP20", key="wf_step2"):
                try:
                    msg = _run_step2()
                    st.success(msg)
                except Exception as e:
                    st.error(f"加载失败: {e}")
        with c2b:
            s2 = st.session_state.wf_auto_status.get("💰 资金流确认", "")
            if s2:
                st.success(s2) if "✅" in s2 else st.error(s2)

        ff20 = st.session_state.get("wf_ff_top20")
        overlap = st.session_state.get("wf_overlap_ff", set())
        if ff20 is not None and not ff20.empty:
            ff20["净额"] = ff20["main_capital"].apply(lambda x: fmt_yuan(x, signed=True))
            ff20["_in_overlap"] = ff20["code"].apply(
                lambda c: "🔥" if str(c).zfill(6) in overlap else "")
            show = ff20[["_in_overlap", "code", "name", "price", "pct_change", "净额"]].copy()
            # 上方用直接列索引 ``ff20[[...]]`` 取件 → 这 5 个键必然存在，全部必需。
            show = rename_strict(show, {
                "_in_overlap": "标记", "code": "代码", "name": "名称",
                "price": "最新价", "pct_change": "涨跌幅(%)",
            }, where="tabs/tab_workflow.py:第2步资金流")
            render_table(round_df(show), pct_cols=["涨跌幅(%)"],
                         num_cols=["最新价"], color_sign=True)
            st.caption("🔥 = 同时出现在涨停池和资金TOP20中")
        else:
            st.info("👆 点击加载资金排名")

    # ══════════════════════════════════════════
    # Step 3: 异常检测
    # ══════════════════════════════════════════
    with st.expander("⚡ 第3步：异动检测", expanded=False):
        c3a, c3b = st.columns([2, 3])
        with c3a:
            if st.button("🔍 扫描全市场异动", key="wf_step3"):
                with st.spinner("扫描中（约15-30秒）..."):
                    try:
                        msg = _run_step3()
                        st.success(msg)
                    except Exception as e:
                        st.error(f"扫描失败: {e}")
        with c3b:
            s3 = st.session_state.wf_auto_status.get("⚡ 异动检测", "")
            if s3:
                st.success(s3) if "✅" in s3 else st.error(s3)

        anomalies = st.session_state.get("wf_anomalies", {})
        if anomalies:
            for name, df in anomalies.items():
                if isinstance(df, pd.DataFrame) and not df.empty:
                    with st.expander(f"{name} ({len(df)} 条)", expanded=False):
                        names = get_stock_name_map()
                        show = df.head(10).copy()
                        if "symbol" in show.columns:
                            show["名称"] = show["symbol"].map(names).fillna("")
                            cols = [c for c in ["symbol", "名称"] if c in show.columns]
                            show = show[cols]
                        render_table(round_df(show))
        else:
            st.info("👆 点击扫描异动")

    # ══════════════════════════════════════════
    # Step 4: K线形态
    # ══════════════════════════════════════════
    with st.expander("🕯️ 第4步：K线形态识别", expanded=False):
        c4a, c4b = st.columns([2, 3])
        with c4a:
            if st.button("🔍 扫描看涨形态", key="wf_step4"):
                with st.spinner("扫描中..."):
                    try:
                        msg = _run_step4()
                        st.success(msg)
                    except Exception as e:
                        st.error(f"扫描失败: {e}")
        with c4b:
            s4 = st.session_state.wf_auto_status.get("🕯️ K线形态", "")
            if s4:
                st.success(s4) if "✅" in s4 else st.error(s4)

        patterns = st.session_state.get("wf_patterns", {})
        if patterns:
            def _is_bullish(name, df):
                if "signal" in df.columns:
                    return (df["signal"] > 0).any()
                return any(b in name for b in ["Bullish", "Hammer", "Morning", "Soldiers"])

            bullish_patterns = {k: v for k, v in patterns.items()
                if isinstance(v, pd.DataFrame) and not v.empty and _is_bullish(k, v)}
            bearish_patterns = {k: v for k, v in patterns.items()
                if isinstance(v, pd.DataFrame) and not v.empty
                and k not in bullish_patterns and not _is_bullish(k, v)}
            names = get_stock_name_map()
            if bullish_patterns:
                st.caption(f"🟢 看涨形态 {len(bullish_patterns)} 种")
                for name, df in bullish_patterns.items():
                    with st.expander(f"🟢 {name} ({len(df)} 只)", expanded=False):
                        show = df.head(10).copy()
                        if "symbol" in show.columns:
                            show["名称"] = show["symbol"].map(names).fillna("")
                        render_table(round_df(show))
            else:
                st.info("未发现看涨形态")
            if bearish_patterns:
                st.caption(f"🔴 看跌形态 {len(bearish_patterns)} 种")
                for name, df in bearish_patterns.items():
                    with st.expander(f"🔴 {name} ({len(df)} 只)", expanded=False):
                        show = df.head(10).copy()
                        if "symbol" in show.columns:
                            show["名称"] = show["symbol"].map(names).fillna("")
                        render_table(round_df(show))
        else:
            st.info("👆 点击扫描K线形态")

    # ══════════════════════════════════════════
    # Step 5: 技术形态确认
    # ══════════════════════════════════════════
    with st.expander("📐 第5步：技术形态确认", expanded=False):
        c5a, c5b = st.columns([2, 3])
        with c5a:
            if st.button("🔍 扫描技术形态", key="wf_step5"):
                with st.spinner("扫描中..."):
                    try:
                        msg = _run_step5()
                        st.success(msg)
                    except Exception as e:
                        st.error(f"扫描失败: {e}")
        with c5b:
            s5 = st.session_state.wf_auto_status.get("📐 技术确认", "")
            if s5:
                st.success(s5) if "✅" in s5 else st.error(s5)

        tech_pats = st.session_state.get("wf_tech_patterns", {})
        if tech_pats:
            for name, df in tech_pats.items():
                if isinstance(df, pd.DataFrame) and not df.empty:
                    if any(kw in name for kw in ["金叉", "突破", "volume_breakout"]):
                        with st.expander(f"📈 {name} ({len(df)} 条)", expanded=False):
                            render_table(round_df(df.head(10)))
        else:
            st.info("👆 点击扫描技术形态")

    # ══════════════════════════════════════════
    # Step 6: 多因子排名
    # ══════════════════════════════════════════
    with st.expander("🎯 第6步：多因子排名", expanded=False):
        c6a, c6b = st.columns([2, 3])
        with c6a:
            if st.button("🎯 计算多因子排名", key="wf_step6"):
                with st.spinner("计算中..."):
                    try:
                        msg = _run_step6()
                        st.success(msg)
                    except Exception as e:
                        st.error(f"计算失败: {e}")
        with c6b:
            s6 = st.session_state.wf_auto_status.get("🎯 多因子排名", "")
            if s6:
                st.success(s6) if "✅" in s6 else st.error(s6)

        ranking = st.session_state.get("wf_ranking")
        if ranking is not None and not ranking.empty:
            names = get_stock_name_map()
            show = ranking.head(30).copy()
            show["名称"] = show["symbol"].map(names).fillna("")
            if "symbol" in show.columns:
                show["symbol"] = show["symbol"].astype(str)
            render_table(round_df(show))
            st.caption(f"✅ 候选池累计: {len(st.session_state.wf_candidates)} 只")
        else:
            st.info("👆 点击计算排名")

    # ══════════════════════════════════════════
    # Step 7: 行业确认
    # ══════════════════════════════════════════
    with st.expander("🔄 第7步：行业轮动确认", expanded=False):
        c7a, c7b = st.columns([2, 3])
        with c7a:
            if st.button("📊 查看行业动量", key="wf_step7"):
                with st.spinner("计算中..."):
                    try:
                        msg = _run_step7()
                        st.success(msg)
                    except Exception as e:
                        st.error(f"计算失败: {e}")
        with c7b:
            s7 = st.session_state.wf_auto_status.get("🔄 行业轮动", "")
            if s7:
                st.success(s7) if "✅" in s7 else st.error(s7)

        momentum = st.session_state.get("wf_industry_momentum")
        if momentum is not None and not momentum.empty:
            render_table(round_df(momentum.head(20)))
        else:
            st.info("👆 点击查看行业动量")

    # ══════════════════════════════════════════
    # Step 8: 候选池汇总 & 一键诊断
    # ══════════════════════════════════════════
    st.divider()
    st.subheader("🎯 候选池汇总")

    candidates = st.session_state.wf_candidates

    # 过滤非个股标的（指数/ETF/债券等）
    valid_codes = _get_valid_stock_codes()
    if valid_codes:
        removed = {c for c in candidates if c not in valid_codes}
        if removed:
            st.session_state.wf_candidates = candidates = candidates & valid_codes

    if candidates:
        cand_list = sorted(candidates)
        name_map = get_stock_name_map()

        # 候选池表格（代码/名称/是否已诊断），替代 st.code 网格
        cand_df = pd.DataFrame({
            "代码": cand_list,
            "名称": [name_map.get(c, "") for c in cand_list],
            "已诊断": ["是" if c in st.session_state.get("_wf_diag_done", set()) else "否"
                       for c in cand_list],
        })
        render_table(cand_df.head(50))

        selected = st.multiselect(
            "选择候选股进行诊断",
            options=cand_list,
            format_func=lambda c: f"{c} — {name_map.get(c, '')}" if name_map.get(c) else c,
            key="wf_selected",
            max_selections=5
        )

        if selected:
            if st.button("🔬 一键诊断选中股票", width='stretch', key="wf_diag"):
                st.session_state.wf_diag_targets = selected
                st.session_state.work_mode = "回测"
                st.rerun()

        c8a, c8b = st.columns(2)
        with c8a:
            if st.button("🗑️ 清空候选池", key="wf_clear"):
                st.session_state.wf_candidates = set()
                st.session_state.wf_auto_status = {}
                st.session_state._deep_diag_done = False
                st.rerun()
        with c8b:
            st.caption(f"当前 {len(candidates)} 只候选")
    else:
        st.info("候选池为空，请点击「🚀 一键自动选股」或逐步执行上述步骤积累候选股")

    # ══════════════════════════════════════════
    # 4维度深度诊断（同花顺AI方法论）
    # ══════════════════════════════════════════
    st.divider()
    st.subheader("🔬 4维度深度诊断")
    st.caption(
        "技术面(40%) + 资金面(30%) + 基本面(20%) → 归一化为基础分；"
        "机构行为＝近 20 日龙虎榜机构净买/净卖的有向加减分（-3~+5），"
        "无记录显示「—」且不扣分"
    )

    if not candidates:
        st.info("候选池为空，请先执行选股步骤")
        return

    cand_list = sorted(candidates)

    # 检查是否有点击「诊断选中」触发的目标
    diag_targets = st.session_state.pop("wf_diag_targets", None)
    if diag_targets:
        _run_deep_diagnostics(diag_targets, name_map)

    if st.button("🔬 对所有候选股执行4维度深度诊断", width='stretch', type="primary", key="wf_deep_diag"):
        _run_deep_diagnostics(cand_list, name_map)

    # 如果自动选股已完成且候选池有股票，自动触发
    if st.session_state.wf_auto_status and not st.session_state.get("_deep_diag_done"):
        st.session_state._deep_diag_done = True
        _run_deep_diagnostics(cand_list, name_map, silent=False)


def _run_deep_diagnostics(codes: list, name_map: dict, silent: bool = False):
    """
    4维度深度诊断：
    1. 技术面 40% — 趋势/均线/RSI/MACD/动量
    2. 资金面 30% — 主力净流入/近10日累计/资金趋势
    3. 基本面 20% — ROE/利润增速/毛利率/负债率
    4. 机构行为 — 近 20 日龙虎榜「机构专用席位」净买卖的有向加减分（-3~+5）
       依据 docs/insti_behavior_2026-12-01.md 的事件研究；无事件不加不扣
    """
    from data.technicals import compute_full_analysis, compute_multitimeframe
    from data.fund_flow import get_fund_flow_summary
    from data.fundamental import fetch_financial_indicators
    from data.institutional import (compute_insti_scores, composite_score,
                                    describe as describe_insti)

    # 机构行为（A1'）：**一次批量查询**近 20 交易日龙虎榜机构净买卖，
    # 不做逐股查询（5000+ 次等值查会退化成全表扫描，本项目实测过）。
    # 🔴 失败必须**显式告知**：静默兜底成空 dict 会让整列显示「—」，
    #    看起来像"没有机构痕迹"，实际是查询没跑成（2026-12-01 踩过）。
    insti_err = ""
    try:
        insti_map = compute_insti_scores()
    except Exception as exc:                      # noqa: BLE001 - 要原样提示给用户
        insti_map = {}
        insti_err = f"{type(exc).__name__}: {exc}"

    if not silent:
        progress = st.progress(0, "正在执行4维度深度诊断...")
        status_text = st.empty()

    results = []
    total = len(codes)

    for i, code in enumerate(codes):
        if not silent:
            status_text.text(f"诊断中: {code} {name_map.get(code, '')} ({i+1}/{total})")

        name = name_map.get(code, "")
        row = {"code": code, "name": name}

        # ── 维度1：技术面 ──
        tech_score = 0
        try:
            tech = compute_full_analysis(code)
            if tech and "error" not in tech:
                row["close"] = tech.get("close")
                row["trend"] = tech.get("trend", {})
                row["rsi14"] = tech.get("rsi14")
                row["ret_20d"] = tech.get("ret_20d")
                row["ret_60d"] = tech.get("ret_60d")
                row["vol_60d"] = tech.get("vol_60d_annual")
                row["ma20"] = tech.get("ma20")
                row["ma60"] = tech.get("ma60")
                row["ma120"] = tech.get("ma120")
                row["macd_hist"] = tech.get("macd_hist")

                # 评分：均线多头排列 (0-30)
                close = tech.get("close", 0)
                ma20 = tech.get("ma20") or 0
                ma60 = tech.get("ma60") or 0
                ma120 = tech.get("ma120") or 0
                if close > ma20 > 0:
                    tech_score += 15
                if close > ma60 > 0:
                    tech_score += 10
                if ma20 > ma60 > 0:
                    tech_score += 5  # 金叉已形成

                # RSI 健康区间 40-70 (0-15)
                rsi = tech.get("rsi14")
                if rsi and 40 <= rsi <= 70:
                    tech_score += 15
                elif rsi and 30 <= rsi < 40:
                    tech_score += 8  # 偏弱但有反弹空间

                # MACD 多头 (0-10)
                macd_h = tech.get("macd_hist")
                if macd_h and macd_h > 0:
                    tech_score += 10

                # 短期动量 (0-10)
                ret20 = tech.get("ret_20d") or 0
                ret60 = tech.get("ret_60d") or 0
                if ret20 > 5:
                    tech_score += 7
                elif ret20 > 0:
                    tech_score += 4
                if ret60 > 10:
                    tech_score += 3

                # 波动率合理 (0-5)
                vol = tech.get("vol_60d_annual") or 0
                if 20 <= vol <= 60:
                    tech_score += 5
                elif vol < 20:
                    tech_score += 2  # 太稳，缺乏动能
            else:
                row["trend"] = {}
        except Exception:
            row["trend"] = {}

        row["tech_score"] = min(tech_score, 70)  # raw max = 70

        # ── 多周期分析 ──
        try:
            mtf = compute_multitimeframe(code)
            row["mtf"] = mtf
            row["mtf_score"] = mtf.get("mtf_score", 0)
            row["mtf_signals"] = mtf.get("resonance_signals", [])
            # 多周期共振加在技术面上
            row["tech_score"] = min(70, row["tech_score"] + row["mtf_score"] // 10)
        except Exception:
            row["mtf"] = {}
            row["mtf_score"] = 0
            row["mtf_signals"] = []

        # ── 维度2：资金面 ──
        flow_score = 0
        try:
            ff = get_fund_flow_summary(code, days=10)
            if ff:
                row["ff_today_yi"] = ff.get("today_main_net_yi", 0)
                row["ff_10d_mean_yi"] = ff.get("mean", 0)
                row["ff_10d_sum_yi"] = round(
                    sum(d.get("main_net_yi", 0) for d in ff.get("recent_days", [])), 4
                )

                # 今日主力净流入 (0-20)
                today_net = ff.get("today_main_net_yi", 0) or 0
                if today_net > 1:
                    flow_score += 20
                elif today_net > 0.3:
                    flow_score += 15
                elif today_net > 0:
                    flow_score += 10

                # 近10日资金趋势 (0-15)
                recent = ff.get("recent_days", [])
                pos_days = sum(1 for d in recent if d.get("main_net_yi", 0) > 0)
                cumsum = row.get("ff_10d_sum_yi", 0) or 0
                if cumsum > 5:
                    flow_score += 15
                elif cumsum > 1:
                    flow_score += 10
                elif cumsum > 0:
                    flow_score += 5
                if pos_days >= 7:
                    flow_score += 5  # 持续流入加分
        except Exception:
            pass

        row["flow_score"] = min(flow_score, 40)  # raw max = 40

        # ── 维度3：基本面 ──
        funda_score = 0
        try:
            fin = fetch_financial_indicators(code)
            if fin:
                roe = fin.get("roe") or 0
                profit_yoy = fin.get("profit_yoy") or 0
                gross_margin = fin.get("gross_margin") or 0
                debt_ratio = fin.get("debt_ratio") or 0
                row["roe"] = roe
                row["profit_yoy"] = profit_yoy
                row["gross_margin"] = gross_margin
                row["debt_ratio"] = debt_ratio

                if roe > 15:
                    funda_score += 12
                elif roe > 10:
                    funda_score += 8
                elif roe > 5:
                    funda_score += 4

                if profit_yoy > 30:
                    funda_score += 8
                elif profit_yoy > 10:
                    funda_score += 5
                elif profit_yoy > 0:
                    funda_score += 2

                if gross_margin > 30:
                    funda_score += 5
                elif gross_margin > 15:
                    funda_score += 2

                if 20 <= debt_ratio <= 70:
                    funda_score += 3
                elif 0 < debt_ratio < 20:
                    funda_score += 1  # 太保守，杠杆利用率低
        except Exception:
            pass

        row["funda_score"] = min(funda_score, 28)

        # ── 维度4：机构行为（A1'）──
        # 依据 docs/insti_behavior_2026-12-01.md：近 20 日龙虎榜「机构净买」未来 5 日
        # 超额 +1.06%、「机构净卖」-2.32%、纯游资 -1.42%。
        # ⇒ 有向加减分（-3 ~ +5）；连板/封单不加分（属游资过热，与"剔除上榜股"一致）。
        _insti = insti_map.get(str(code).zfill(6))
        if _insti:
            row["insti_score"] = int(_insti["score"])
            row["insti_has_event"] = True
            row["insti_disp"] = f"{int(_insti['score']):+d}"
            row["insti_entry"] = _insti
        else:
            row["insti_score"] = 0
            row["insti_has_event"] = False
            row["insti_disp"] = "—"          # 无事件 ≠ 0 分，UI 必须可区分
            row["insti_entry"] = {}

        # ── 综合评分 ──
        # 基础分：技术/资金/基本面（满分 90）归一到 100；
        # 机构行为是**额外**有向分：有事件才加/扣，无事件不惩罚。
        row["composite"] = composite_score(
            row["tech_score"], row["flow_score"], row["funda_score"],
            row["insti_score"])

        # 评级
        _comp = row["composite"]
        if _comp >= 70:
            row["rating"] = "🟢 强烈关注"
        elif _comp >= 55:
            row["rating"] = "🟡 可关注"
        elif _comp >= 40:
            row["rating"] = "🟠 观察"
        else:
            row["rating"] = "🔴 暂不建议"

        results.append(row)

        if not silent:
            progress.progress((i + 1) / total)

    if not silent:
        progress.empty()
        status_text.empty()

    if not results:
        st.warning("诊断失败，未获取到任何股票数据")
        return

    # ── 排序并展示 ──
    df_diag = pd.DataFrame(results)
    df_diag = df_diag.sort_values("composite", ascending=False).reset_index(drop=True)

    # 摘要统计
    green = int((df_diag["composite"] >= 70).sum())
    yellow = int(((df_diag["composite"] >= 55) & (df_diag["composite"] < 70)).sum())
    orange = int(((df_diag["composite"] >= 40) & (df_diag["composite"] < 55)).sum())
    red = int((df_diag["composite"] < 40).sum())

    mc1, mc2, mc3, mc4 = st.columns(4)
    mc1.metric("🟢 强烈关注", f"{green} 只")
    mc2.metric("🟡 可关注", f"{yellow} 只")
    mc3.metric("🟠 观察", f"{orange} 只")
    mc4.metric("🔴 暂不建议", f"{red} 只")

    # 机构行为的"存活状态"：只看表格容易误判成"全都没数据"
    if insti_err:
        st.warning(
            f"⚠️ 机构行为数据查询失败（{insti_err}）→ 本表该列全部显示「—」。"
            "这**不是**“没有机构痕迹”，而是数据没取到。")
    else:
        _n_has = int(df_diag["insti_has_event"].sum())
        _n_pos = int((df_diag["insti_score"] > 0).sum())
        _n_neg = int((df_diag["insti_score"] < 0).sum())
        st.caption(
            f"机构行为（近 20 交易日龙虎榜机构专用席位）：{len(df_diag)} 只候选中 "
            f"**{_n_has} 只**有记录（加分 {_n_pos} · 扣分 {_n_neg}），其余显示「—」；"
            "「—」＝无记录，**不扣分**。")

    st.divider()

    # 诊断结果表
    display = df_diag.copy()
    show_cols = ["code", "name", "composite", "rating",
                 "tech_score", "flow_score", "funda_score", "insti_disp"]
    show_cols += [c for c in ["close", "ret_20d", "rsi14", "ff_today_yi", "roe", "profit_yoy"]
                  if c in display.columns]
    show_cols = [c for c in show_cols if c in display.columns]
    display = display[show_cols]

    # 列名中文化
    rename = {
        "code": "代码", "name": "名称", "composite": "综合分",
        "rating": "评级", "tech_score": "技术面",
        "flow_score": "资金面", "funda_score": "基本面",
        "insti_disp": "机构行为",
        "close": "最新价", "ret_20d": "20日收益%",
        "rsi14": "RSI(14)", "ff_today_yi": "今日主力(亿)",
        "roe": "ROE(%)", "profit_yoy": "利润增速%",
    }
    # show_cols 已按存在性过滤（见上方 `if c in display.columns`），故这些键**按设计**可能缺失
    # → 用 tolerant 并把缺失列显式提示给用户，而不是无声丢列。
    display, _missing_cols = rename_tolerant(
        display, rename, where="tabs/tab_workflow.py:深度诊断表")
    if _missing_cols:
        st.caption(f"⚠️ 本页暂缺列（上游未提供）: {', '.join(_missing_cols)}")

    render_table(
        round_df(display),
        progress_cols=["综合分"],
        progress_format="%.1f",
    )

    # ── 每只股票详细展开 ──
    st.divider()
    st.subheader("📋 个股详细诊断报告")

    # 汇总结论卡（结论前置）
    conclusion_card(
        f"多头 {green} · 关注 {yellow} · 观察 {orange} · 回避 {red}",
        [f"综合评分 TOP1: {df_diag.iloc[0]['name']} ({df_diag.iloc[0]['code']}) {df_diag.iloc[0]['composite']}分",
         f"技术面最高 {int(df_diag['tech_score'].max())}/70 · 资金面最高 {int(df_diag['flow_score'].max())}/40",
         f"样本 {len(results)} 只 · 按综合分从高到低排序"],
        tone="bull" if green else ("info" if yellow else "flat"),
        title="深度诊断结论",
    )

    for _, r in df_diag.iterrows():
        code = r["code"]
        name = r.get("name", "")
        trend = r.get("trend", {}) or {}

        _grade = ("bull" if r["composite"] >= 70
                  else "info" if r["composite"] >= 55
                  else "warn" if r["composite"] >= 40 else "bear")
        with st.expander(f"{r['rating']} {code} {name} — 综合 {r['composite']} 分"):
            top_l, top_r = st.columns([1, 3])
            with top_l:
                badge(_grade, score=r["composite"])
            with top_r:
                st.caption(
                    f"技术面 {r['tech_score']}/70 · 资金面 {r['flow_score']}/40 · "
                    f"基本面 {r['funda_score']}/28 · 机构 {r.get('insti_disp', '—')}")

            ca1, ca2 = st.columns(2)
            with ca1:
                diagnosis_section("技术面", "🔧", r["tech_score"], 70, [
                    ("趋势状态", trend.get('status', 'N/A')),
                    ("20日收益", f"{r.get('ret_20d', 'N/A')}%"),
                    ("RSI(14)", r.get('rsi14', 'N/A')),
                    ("60日波动", f"{r.get('vol_60d', 'N/A')}%"),
                    ("MA20", r.get('ma20', 'N/A')),
                    ("MA60", r.get('ma60', 'N/A')),
                ])
                mtf_signals = r.get("mtf_signals", [])
                if mtf_signals:
                    st.caption("🔄 多周期共振: " + " / ".join(
                        sig.get('type', '') for sig in mtf_signals))
                if r.get("mtf_score", 0) > 0:
                    st.caption(f"多周期评分 {r['mtf_score']}/100")
            with ca2:
                diagnosis_section("资金面", "💰", r["flow_score"], 40, [
                    ("今日主力净流入", f"{r.get('ff_today_yi', 'N/A')} 亿"),
                    ("近10日均值", f"{r.get('ff_10d_mean_yi', 'N/A')} 亿"),
                    ("近10日累计", f"{r.get('ff_10d_sum_yi', 'N/A')} 亿"),
                ])

            cb1, cb2 = st.columns(2)
            with cb1:
                diagnosis_section("基本面", "📊", r["funda_score"], 28, [
                    ("ROE", f"{r.get('roe', 'N/A')}%"),
                    ("利润增速", f"{r.get('profit_yoy', 'N/A')}%"),
                    ("毛利率", f"{r.get('gross_margin', 'N/A')}%"),
                    ("负债率", f"{r.get('debt_ratio', 'N/A')}%"),
                ])
            with cb2:
                _sc = int(r.get("insti_score", 0))
                _has = bool(r.get("insti_has_event"))
                items = (describe_insti(r.get("insti_entry")) if _has
                         else [("窗口内无龙虎榜记录", "无事件不扣分，显示「—」")])
                # 满分按 +5 计；负分时进度条为空、颜色转跌色（有意为之）
                diagnosis_section("机构行为", "🏛️", _sc, 5, items)

            act1, act2 = st.columns(2)
            with act1:
                if st.button("🔬 个股诊断细看", key=f"wf_goto_{code}", width='stretch'):
                    _goto_diagnosis(code)
            with act2:
                if st.button("⭐ 加自选", key=f"wf_watch_{code}", width='stretch'):
                    from data.database import add_to_watchlist
                    ok = add_to_watchlist(code, name)
                    st.toast(f"✅ {name or code} 已加入自选" if ok else "⚠️ 加入自选失败")

    st.success(f"✅ 深度诊断完成！共分析 {len(results)} 只候选股")
