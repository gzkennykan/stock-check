"""
WinnerK股票查询系统 — Streamlit 可视化界面
运行: streamlit run app.py
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))

import streamlit as st

from strategies import MACrossStrategy, MACDStrategy, RSIStrategy
from strategies import BollingerStrategy, TripleMAStrategy, KDJStrategy
from strategies import DonchianStrategy, ATRStrategy

st.set_page_config(page_title="WinnerK股票查询系统", page_icon="📈", layout="wide")

from ui.theme import apply_global_css
apply_global_css()

from ui.components import render_onboarding
render_onboarding()


def _is_lock_error(msg: str) -> bool:
    """判断是否为 DuckDB 文件锁被占用的瞬时错误（常因后台定时任务/另一个实例同步中）。"""
    m = str(msg)
    return any(pat in m for pat in (
        "Cannot open file", "另一个程序正在使用此文件", "already open",
        "Could not set lock", "lock", "being used by another process",
    ))


# 启动期锁重试预算：总睡眠 ≤3s。
# 瞬时锁（另一个实例/后台任务短暂占用）确实存在，值得等；但原先 1.5+3+4.5+6=15s
# 会让「同时开着第二个实例」时首屏被硬拖长 15s，代价过大 —— 压到 1.0+2.0=3.0s。
# 尝试次数 = len(_LOCK_RETRY_DELAYS) + 1（首跑 + 每次重试）。
_LOCK_RETRY_DELAYS: tuple[float, ...] = (1.0, 2.0)


def _startup_tdx_sync():
    """
    启动时自动从通达信本地 .day 文件增量同步到 DuckDB。
    每个浏览器会话仅执行一次，增量模式（每只股票只读末尾 160 字节），
    5000+ 只股票约 1-3 秒完成。
    """
    if "_tdx_startup_sync_done" in st.session_state:
        return

    # 先标记完成，防止异常时重复触发
    st.session_state._tdx_startup_sync_done = True

    from config import get_tdx_vipdoc_path
    from data.sync import sync_from_tdx
    from data.database import get_db_stats

    vipdoc_path = get_tdx_vipdoc_path()

    if vipdoc_path is None:
        st.session_state._tdx_startup_result = {
            "status": "not_found",
            "message": "未检测到券商客户端 (通达信) 数据目录"
        }
        return

    import time as _t

    last_exc = None
    stats_after = None
    result = None
    # 数据库文件锁（另一个进程同步中）通常是瞬时：按 _LOCK_RETRY_DELAYS 重试，
    # 总睡眠预算 ≤3s（见 _LOCK_RETRY_DELAYS 注释）。
    for attempt in range(len(_LOCK_RETRY_DELAYS) + 1):
        try:
            stats_after = get_db_stats()
            result = sync_from_tdx(str(vipdoc_path), full_import=False)
            last_exc = None
            break
        except Exception as e:
            last_exc = e
            if not _is_lock_error(str(e)):
                break
            if attempt < len(_LOCK_RETRY_DELAYS):
                _t.sleep(_LOCK_RETRY_DELAYS[attempt])

    if last_exc is not None:
        if _is_lock_error(str(last_exc)):
            # 重试后仍被占用 → 友好降级，允许下次交互手动重试
            st.session_state._tdx_startup_result = {
                "status": "locked",
                "message": "数据库暂时被占用（可能正在后台同步），稍后重试",
            }
        else:
            st.session_state._tdx_startup_result = {
                "status": "error",
                "message": str(last_exc),
            }
        return

    if result.get("errors") and any(
        "未找到券商客户端目录" in str(e) for e in result["errors"]
    ):
        st.session_state._tdx_startup_result = {
            "status": "no_path",
            "message": "vipdoc 目录为空或不存在 .day 文件"
        }
        return

    new_stocks = result.get("imported", 0)
    skipped = result.get("skipped", 0)
    errors = result.get("errors", [])

    st.session_state._tdx_startup_result = {
        "status": "ok",
        "new_stocks": new_stocks,
        "skipped": skipped,
        "errors": errors,
        "vipdoc_path": str(vipdoc_path),
        "stock_count": stats_after.get("stock_count", 0),
        "max_date": stats_after.get("max_date", ""),
    }


def _qfq_gap() -> str | None:
    """返回「前复权需要补刷」的原因描述；不需要补刷时返回 None。

    为什么要先做这个便宜检查：refresh_qfq 的回看窗口是 30 天，无脑每次启动都
    跑会把窗口内**所有**除权股重算一遍（实测 286 只 ≈ 60s）。用几个只读主键的
    MAX 挡住绝大多数「本来就对齐」的启动，只在真需要时才付这个代价。

    两道判据，任一命中即补刷：
      1) 因子表落后 K 线表 —— 有新交易日没补因子行；
      2) 水位线落后 K 线表最大日 —— 抓「步骤(a) 补完因子、步骤(b) 重算除权股
         时被中断」的半成品。
         🔴 只靠判据 1 会漏掉这种半成品：那时**因子行数已经对齐**了（(a) 用
         「沿用上一交易日因子」把所有缺行补齐），闸门会误判「无需刷新」，
         让除权股一直挂在旧锚点上 —— 必须靠水位线才能识别。
         refresh_qfq 只在**全部**跑完才推进水位线，所以水位线落后 = 上次没跑完。
    """
    from data.database import get_connection

    try:
        row = get_connection().execute(
            "SELECT (SELECT MAX(trade_date) FROM daily_kline),"
            "       (SELECT MAX(trade_date) FROM adjust_factor)"
        ).fetchone()
    except Exception:
        return None
    if not row or row[0] is None:
        return None
    kmax_s = str(row[0])
    fmax = row[1]
    if fmax is None or str(fmax) < kmax_s:
        return f"因子表 {fmax} → K线 {kmax_s}"

    try:
        w = get_connection().execute(
            "SELECT v FROM qfq_state WHERE k = 'last_refresh'").fetchone()
        wm = str(w[0]) if w and w[0] else None
    except Exception:
        # qfq_state 不存在 → 从未刷新过 → 视为有缺口（让刷新去建表）
        wm = None
    if wm is None or wm < kmax_s:
        return f"上次刷新 {wm or '从未'} → K线 {kmax_s}"
    return None


def _startup_qfq_refresh():
    """启动时若检测到「因子落后于 K 线」，后台补跑前复权增量刷新。

    🔴 为什么必须有这一步：`_startup_tdx_sync` 只把 TDX 的**原始价**导进
    daily_kline，而 daily_kline 物化的是**前复权价**。用户通常 16:30 之后才能
    从券商下载日线（实测 2026-09-21 是 17:25），下载完立刻打开应用就会把新
    交易日导进来；此时若不做本步，当天发生除权的个股（实测 286 只）整条前复权
    历史仍挂在**旧锚点**上，要等定时任务跑完才对 —— 这段窗口里看到的除权股
    历史是错的。

    后台 daemon 线程执行（与 _startup_fund_flow_sync 同一模式），不阻塞首屏。
    get_connection() 按线程隔离，写线程与 UI 读线程各持一条连接。
    """
    import threading

    if "_qfq_startup_done" in st.session_state:
        return
    st.session_state._qfq_startup_done = True

    gap = _qfq_gap()
    if gap is None:
        return

    st.session_state._qfq_startup_result = {"status": "running", "gap": gap}

    def _do():
        import time as _t

        from config import get_tdx_vipdoc_path
        from tools.refresh_qfq import run_incremental

        last_exc = None
        res = None
        # 与 _startup_tdx_sync 同一套锁重试预算：定时任务/另一个实例可能正在写库。
        for attempt in range(len(_LOCK_RETRY_DELAYS) + 1):
            try:
                res = run_incremental(get_tdx_vipdoc_path())
                last_exc = None
                break
            except Exception as e:
                last_exc = e
                if not _is_lock_error(str(e)):
                    break
                if attempt < len(_LOCK_RETRY_DELAYS):
                    _t.sleep(_LOCK_RETRY_DELAYS[attempt])

        try:
            if last_exc is not None:
                st.session_state._qfq_startup_result = {
                    "status": "locked" if _is_lock_error(str(last_exc)) else "error",
                    "message": str(last_exc)[:200],
                    "gap": gap,
                }
            else:
                st.session_state._qfq_startup_result = {
                    "status": "ok",
                    "gap": gap,
                    "added": res.get("added", 0),
                    "refreshed": res.get("refreshed", 0),
                }
        except Exception:
            # 后台线程可能无会话上下文，吞掉避免打印未捕获 traceback
            pass

    threading.Thread(target=_do, daemon=True).start()


def _startup_fund_flow_sync():
    """
    启动时后台抓取全市场资金流快照（同花顺源）。
    使用 daemon 线程不阻塞启动，结果就绪后自动写入 session_state。

    ⚠️ 启动时（尤其盘中打开应用）抓到的可能是**不完整快照**（未收盘数据）。
    归属与写入时点由 data.fund_flow.sync_fund_flow_snapshot 把关：归属日取库内最新
    交易日，且仅在判定「已收盘」时写入；**权威快照由每日链路在收盘后写入**，
    届时同归属日的覆盖写入会把启动时的脏快照刷成收盘版。
    """
    import threading

    if "_ff_startup_sync_done" in st.session_state:
        return
    st.session_state._ff_startup_sync_done = True

    def _do_sync():
        from data.fund_flow import sync_fund_flow_snapshot
        try:
            result = sync_fund_flow_snapshot()
        except Exception as e:
            result = {"status": "error", "message": str(e)}
        try:
            st.session_state._ff_startup_result = result
        except Exception:
            # 后台线程可能无会话上下文或线程不安全，吞掉避免打印未捕获 traceback
            pass

    t = threading.Thread(target=_do_sync, daemon=True)
    t.start()


_startup_tdx_sync()
# 前复权增量刷新：必须在 _startup_tdx_sync 之后（刚导进来的新交易日会让因子表
# 落后于 K 线表）。无缺口时零开销；有缺口才在后台线程补刷，不阻塞首屏。
_startup_qfq_refresh()
# 资金流同步：后台线程在启动时抓取当日全市场资金流快照（不阻塞启动）。
# 若接口慢/失败，get_fund_flow_data() 会有自愈同步兜底。
_startup_fund_flow_sync()


STRATEGY_MAP = {
    "双均线 (MA Cross)": MACrossStrategy,
    "MACD": MACDStrategy,
    "RSI 超买超卖": RSIStrategy,
    "布林带 (Bollinger)": BollingerStrategy,
    "三均线 (Triple MA)": TripleMAStrategy,
    "KDJ": KDJStrategy,
    "唐奇安通道 (Donchian)": DonchianStrategy,
    "ATR动态跟踪": ATRStrategy,
}

HOT_STOCKS = {
    "招商银行": "600036",
    "贵州茅台": "600519",
    "宁德时代": "300750",
    "平安银行": "000001",
    "比亚迪": "002594",
}

# =========================== 页面导航（侧边栏分组） ===========================
# 20 个页面按「首页 / 市场分析 / 策略研究 / 数据」四组放侧边栏；
# 每次只渲染当前选中的页面（st.navigation），比原先多 tab 全渲染更快。

from tabs.tab_home import render as render_home
from tabs.tab_workflow import render as render_wf
from tabs.tab_ai import render as render_ai
from tabs.tab1_backtest import render as render_tab1
from tabs.tab2_compare import render as render_tab2
from tabs.tab3_optimize import render as render_tab3
from tabs.tab_performance import render as render_perf
from tabs.tab_ml import render as render_ml
from tabs.tab_signal_validation import render as render_sv
from tabs.tab5_market_rank import render as render_tab4
from tabs.tab_screener import render as render_sc
from tabs.tab9_lhb import render as render_lhb
from tabs.tab_watchlist import render as render_wl
from tabs.tab11_portfolio import render as render_tab8
from tabs.tab12_northbound import render as render_tab9
from tabs.tab13_fundamental import render as render_tab10
from tabs.tab14_industry import render as render_tab11
from tabs.tab15_database import render as render_tab12
from tabs.tab16_advanced import render as render_tab13
from tabs.tab_strategy_templates import render as render_stpl

PAGES = {
    "🏠 首页": [
        st.Page(render_home, title="今日概览", icon="🏠", url_path="home"),
    ],
    "📈 市场分析": [
        st.Page(render_wf, title="选股工作流", icon="📋", url_path="workflow"),
        st.Page(render_sc, title="智能选股", icon="🧠", url_path="screener"),
        st.Page(render_tab4, title="资金排名", icon="💰", url_path="market-rank"),
        st.Page(render_lhb, title="龙虎榜", icon="🐉", url_path="lhb"),
        st.Page(render_wl, title="自选股", icon="⭐", url_path="watchlist"),
        st.Page(render_tab11, title="行业资金轮动", icon="🏭", url_path="industry"),
        st.Page(render_tab9, title="北向&融资", icon="🌏", url_path="northbound"),
        st.Page(render_tab10, title="财务分析", icon="📊", url_path="fundamental"),
        st.Page(render_ai, title="AI智能分析", icon="🤖", url_path="ai"),
    ],
    "🧪 策略研究": [
        st.Page(render_tab1, title="单策略回测", icon="📊", url_path="backtest"),
        st.Page(render_tab2, title="策略对比", icon="📋", url_path="compare"),
        st.Page(render_tab3, title="参数优化", icon="🔧", url_path="optimize"),
        st.Page(render_perf, title="绩效分析", icon="📈", url_path="performance"),
        st.Page(render_tab8, title="组合回测", icon="🧺", url_path="portfolio"),
        st.Page(render_ml, title="ML因子研究", icon="🧠", url_path="ml"),
        st.Page(render_sv, title="信号验证", icon="📡", url_path="signal-validation"),
        st.Page(render_stpl, title="策略模板 · 信号验证", icon="🧩", url_path="strategy-templates"),
        st.Page(render_tab13, title="量化工具箱", icon="🔬", url_path="advanced"),
    ],
    "🗄️ 数据": [
        st.Page(render_tab12, title="数据中心", icon="🗄️", url_path="database"),
    ],
}

# 用自定义侧边栏导航：把程序名放在导航之上（Streamlit 自动导航会钉在侧边栏顶部，
# 无法把标题放到它上面，故用 position="hidden" + st.sidebar.page_link 手排）。
pg = st.navigation(PAGES, position="hidden")

# =========================== 侧边栏（四区：标题 → 导航 → 全局控制 → 页内上下文） ===========================
# ① 标题区（程序名，置于导航之上）
# ② 导航区（分组 + 各页面链接，手排）
# ③ 全局控制区（工作模式/搜索/快捷选股/数据状态）→ ui.sidebar.render_global_controls
# ④ 页内上下文 → 回测参数折叠以保留共享状态；自动日报/推送折叠。
from ui.sidebar import (
    render_title, render_page_nav, render_global_controls,
    render_backtest_params, render_settings,
)

render_title()
render_page_nav(PAGES, current_url_path=pg.url_path)
st.sidebar.divider()
render_global_controls(HOT_STOCKS)
st.sidebar.divider()
render_backtest_params(STRATEGY_MAP)
st.sidebar.divider()
render_settings()

# =========================== 页面路由 ===========================
pg.run()
