"""Tab 🏠 今日概览 — 一屏看清：数据新鲜度 / 我的自选 / 今日资金。

设计约束（见 docs/ui-refresh）：
  - 只读首页：不写数据库、不写文件、不触发同步；
  - 所有耗时调用包 @st.cache_data，避免每次重跑都打接口；
  - 颜色一律引用 ui.theme token（红涨绿跌），禁止硬编码色值；
  - 重量级 data.* 依赖放入函数内延迟 import，避免拖慢启动。

注意：本仓库 tab 模块约定——只定义 render()，不在模块末调用，也不写 __main__。
"""
import streamlit as st
import pandas as pd

from ui.components import page_header, empty_state, nav_link
from ui.theme import UP, DOWN, TEXT, MUTED, BG, BORDER, RADIUS_SM
from utils import render_table


# ═══════════════════════ 只读取数（全部带缓存） ═══════════════════════

@st.cache_data(ttl=300, show_spinner=False)
def _cached_db_stats() -> dict:
    """数据库统计（股票数 / 行数 / 最新交易日 / 库大小）。"""
    from data.database import get_db_stats
    return get_db_stats()


@st.cache_data(ttl=300, show_spinner=False)
def _cached_watchlist() -> pd.DataFrame:
    """全部自选股。"""
    from data.database import get_watchlist
    return get_watchlist()


@st.cache_data(ttl=300, show_spinner=False)
def _cached_name_map() -> dict:
    """代码 → 名称映射（兜底补名用）。"""
    from data.database import get_stock_name_map
    return get_stock_name_map()


@st.cache_data(ttl=300, show_spinner=False)
def _cached_watchlist_quotes(codes: tuple) -> pd.DataFrame:
    """自选股行情快照（来自全市场行情缓存）。codes 传 tuple 以便缓存哈希。"""
    if not codes:
        return pd.DataFrame()
    from data.screener import get_stock_list
    all_stocks = get_stock_list()
    if all_stocks is None or all_stocks.empty:
        return pd.DataFrame()
    codes_list = [str(c).zfill(6) for c in codes]
    return all_stocks[all_stocks["code"].astype(str).isin(codes_list)].copy()


@st.cache_data(ttl=300, show_spinner=False)
def _cached_fund_flow_ranking(limit: int = 10) -> pd.DataFrame:
    """当日资金流排名（按主力净额降序）。"""
    from data.database import get_fund_flow_ranking
    return get_fund_flow_ranking(limit=limit)


# ═══════════════════════ 小工具 ═══════════════════════

def _short(err, n: int = 80) -> str:
    """压缩异常信息，避免长堆栈刷屏。"""
    return str(err).replace("\n", " ")[:n]


def _col(df: pd.DataFrame, name: str) -> pd.Series:
    """安全取列：缺列时返回等长空序列，保证后续计算不抛错。"""
    if name in df.columns:
        return df[name]
    return pd.Series([None] * len(df), index=df.index)


def _kpi(label: str, value: str, color: str = None) -> None:
    """主区一行内的小指标卡（数字按 token 着色，红涨绿跌）。"""
    st.markdown(
        f'<div style="border:1px solid {BORDER};border-radius:{RADIUS_SM}px;'
        f'background:{BG};padding:10px 14px">'
        f'<div style="font-size:12px;color:{MUTED}">{label}</div>'
        f'<div style="font-size:20px;font-weight:600;color:{color or TEXT}">{value}</div>'
        f'</div>',
        unsafe_allow_html=True,
    )


def _sync_caption() -> str:
    """汇总启动同步状态（参照 ui/sidebar._data_status 的判定，输出到主区）。

    服务刚启动、后台线程未完成时对应键可能不存在 → 一律用 .get() 兜底为「同步中…」。
    """
    sync = st.session_state.get("_tdx_startup_result", {})
    st_s = sync.get("status")
    if st_s == "ok":
        tdx = f"券商已同步 {sync.get('new_stocks', 0)} 只 · 最新 {sync.get('max_date') or 'N/A'}"
    elif st_s in ("not_found", "no_path"):
        tdx = "券商本地未检测到 → 在线获取"
    elif st_s == "locked":
        tdx = "数据库暂被占用"
    elif st_s == "error":
        tdx = "券商同步失败"
    else:
        tdx = "同步中…"

    ff = st.session_state.get("_ff_startup_result", {})
    ff_s = ff.get("status")
    if ff_s == "ok":
        ff_txt = f"资金流快照 {ff.get('date', '')} · {ff.get('count', 0)}只"
    elif ff_s == "error":
        ff_txt = f"资金流 {str(ff.get('message', '未同步'))[:60]}"
    else:
        ff_txt = "同步中…"

    return f"📡 {tdx}　|　💰 {ff_txt}"


# ═══════════════════════ b) 数据新鲜度 ═══════════════════════

def _render_freshness() -> None:
    st.subheader("📡 数据新鲜度")
    try:
        stats = _cached_db_stats() or {}
    except Exception as e:
        # DuckDB 文件可能被后台定时任务锁定 → 友好降级，绝不让整页崩掉
        st.warning(f"数据库暂被占用，稍后重试。（{_short(e)}）")
        return

    c1, c2, c3, c4 = st.columns(4)
    with c1:
        st.metric("股票数", f"{int(stats.get('stock_count', 0) or 0):,}")
    with c2:
        st.metric("数据行数", f"{int(stats.get('total_rows', 0) or 0):,}")
    with c3:
        st.metric("最新交易日", stats.get("max_date") or "—")
    with c4:
        st.metric("库大小(MB)", f"{float(stats.get('db_size_mb', 0) or 0):.1f}")

    st.caption(_sync_caption())


# ═══════════════════════ c) 自选股快照 ═══════════════════════

def _render_watchlist() -> None:
    st.subheader("⭐ 我的自选")

    try:
        wl = _cached_watchlist()
    except Exception as e:
        st.warning(f"自选股读取失败，稍后重试。（{_short(e)}）")
        return

    if wl is None or wl.empty:
        empty_state("⭐", "还没有自选股", "在「自选股」页添加，或点侧边栏「快捷选股」")
        nav_link("watchlist", "前往「自选股」页 →")
        return

    codes = tuple(wl["symbol"].astype(str).str.zfill(6).tolist())

    try:
        quotes = _cached_watchlist_quotes(codes)
    except Exception as e:
        st.warning(f"行情获取异常，稍后重试。（{_short(e)}）")
        quotes = pd.DataFrame()

    if quotes is None or quotes.empty:
        empty_state("📭", "暂无法获取行情", "行情源不可用或不在本地缓存中，请稍后重试")
        return

    pct = pd.to_numeric(_col(quotes, "pct_change"), errors="coerce")
    up_cnt = int((pct > 0).sum())
    down_cnt = int((pct < 0).sum())
    avg_pct = float(pct.mean()) if pct.notna().any() else 0.0

    k1, k2, k3 = st.columns(3)
    with k1:
        _kpi("📈 上涨", f"{up_cnt} 只", UP)
    with k2:
        _kpi("📉 下跌", f"{down_cnt} 只", DOWN)
    with k3:
        _kpi("均涨跌", f"{avg_pct:+.2f}%", UP if avg_pct > 0 else (DOWN if avg_pct < 0 else MUTED))

    try:
        name_map = _cached_name_map()
    except Exception:
        name_map = {}

    # 名称逐行兜底：有名字用名字，空/NaN 才回退 name_map
    codes_str = quotes["code"].astype(str).str.zfill(6)
    raw_names = _col(quotes, "name").astype(str).replace({"nan": "", "None": ""}).str.strip()
    fallback = codes_str.map(name_map).fillna("")
    names = raw_names.where(raw_names.ne(""), fallback)

    display = pd.DataFrame({
        "代码": codes_str,
        "名称": names.values,
        "最新价": pd.to_numeric(_col(quotes, "price"), errors="coerce").round(2),
        "涨跌幅(%)": pct.round(2).values,
    })
    display = display.sort_values("涨跌幅(%)", ascending=False, na_position="last")

    render_table(display, pct_cols=["涨跌幅(%)"], num_cols=["最新价"], color_sign=True)


# ═══════════════════════ d) 今日资金 TOP10 ═══════════════════════

def _render_fund_flow() -> None:
    st.subheader("💰 今日资金 TOP10")

    try:
        ff = _cached_fund_flow_ranking(10)
    except Exception as e:
        st.warning(f"资金流数据读取失败，稍后重试。（{_short(e)}）")
        return

    if ff is None or ff.empty:
        empty_state("💰", "暂无资金流数据", "当日资金流快照尚未生成，可稍后在数据中心刷新")
        nav_link("database", "前往「数据中心」→")
        return

    try:
        name_map = _cached_name_map()
    except Exception:
        name_map = {}

    # 名称逐行兜底：有名字用名字，空/NaN 才回退 name_map
    codes_str = ff["symbol"].astype(str).str.zfill(6)
    raw_names = _col(ff, "name").astype(str).replace({"nan": "", "None": ""}).str.strip()
    fallback = codes_str.map(name_map).fillna("")
    names = raw_names.where(raw_names.ne(""), fallback)

    main_net_yi = pd.to_numeric(_col(ff, "main_net"), errors="coerce") / 1e8

    display = pd.DataFrame({
        "代码": codes_str,
        "名称": names.values,
        "最新价": pd.to_numeric(_col(ff, "price"), errors="coerce").round(2),
        "涨跌幅(%)": pd.to_numeric(_col(ff, "pct_change"), errors="coerce").round(2).values,
        "主力净额(亿)": main_net_yi.round(2).values,
        "换手率(%)": pd.to_numeric(_col(ff, "turnover_rate"), errors="coerce").round(2).values,
    }).head(10)

    render_table(
        display,
        pct_cols=["涨跌幅(%)"],
        money_cols=["主力净额(亿)"],
        num_cols=["最新价", "换手率(%)"],
        color_sign=True,
    )


# ═══════════════════════ e) 快捷入口 ═══════════════════════

def _render_quick_links() -> None:
    st.subheader("🚀 快捷入口")
    # 每个入口渲染成一张卡片（方案 B：白底描边卡 + 一行说明）。
    # label 只写纯文字：图标由 app.py 中 st.Page(..., icon=...) 统一提供。
    # 若在 label 里再写一遍 emoji，st.page_link 会「页面 icon + label 内嵌 icon」
    # 叠加渲染，出现双图标。
    # 说明文案依据各页面模块顶部 docstring 与 render() 文案撰写，≤14 字、不含营销话术。
    links = [
        ("workflow", "选股工作流", "按步骤走完整流程"),
        ("screener", "智能选股", "按条件批量筛股"),
        ("backtest", "单策略回测", "单只股票历史回测"),
        ("database", "数据中心", "本地数据库管理与下载"),
    ]
    cols = st.columns(len(links))
    for col, (url_path, label, desc) in zip(cols, links):
        with col:
            # st.container(key=...) → 官方 .st-key-quicklink-<url_path> 挂载点，
            # 卡片外观由 ui/theme.py 的 B4b 段 CSS 驱动。
            with st.container(key=f"quicklink-{url_path}"):
                nav_link(url_path, label)
                st.caption(desc)


# ═══════════════════════ 页面入口 ═══════════════════════

def render() -> None:
    """渲染「今日概览」首页（只读）。"""
    asof = None
    try:
        stats = _cached_db_stats() or {}
        if stats.get("max_date"):
            asof = f"数据截止 {stats['max_date']}"
    except Exception:
        asof = None

    page_header("今日概览", "一屏看清：数据新鲜度 / 我的自选 / 今日资金", asof=asof)

    _render_freshness()
    st.divider()
    _render_watchlist()
    st.divider()
    _render_fund_flow()
    st.divider()
    _render_quick_links()
    st.divider()
    st.caption("本软件仅供学习研究使用，不构成任何投资建议。股市有风险，投资需谨慎。")
