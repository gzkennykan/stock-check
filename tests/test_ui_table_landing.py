# -*- coding: utf-8 -*-
"""守卫：P1-B「UI 试点」—— 统一表格 ``render_table`` 落地 + ``page_header`` 铺开 + 涨跌配色语义。

🔴 证伪力映射（改坏了哪个会红）
------------------------------------------------
| 变异 | 结果 |
|---|---|
| 把 ``sign_color`` 正/负着色写反（涨绿跌红） | ``test_color_semantics_up_red_down_green`` 红 |
| 把 ``ui.theme.UP`` / ``DOWN`` 对调或改值 | 同上 红 |
| ``style_pct_col`` 不再把色值写进单元格 | ``test_style_pct_col_applies_red_green`` 红 |
| 试点页回退成裸 ``st.dataframe(...)`` | ``test_no_bare_dataframe_in_pilot_pages`` 红（按页计数 != 0） |
| 计数函数本身失效（发现不了 ``st.dataframe``） | ``test_counter_has_falsification_power`` 红 |
| ``render_table`` 破坏向后兼容（旧调用点抛错） | ``test_render_table_callpoints_runnable`` 红 |
| 4 个试点页渲染即抛异常 / 页头丢失 | ``test_pilot_*_renders`` 红 |

背景：首批试点 4 页 = ``tab_home``（今日概览）/ ``tab_screener``（智能选股）/
``tab5_market_rank``（资金排名）/ ``tab9_lhb``（龙虎榜 & 涨停板）。
M19 扩面 4 页 = ``tab_workflow``（每日工作流）/ ``tab16_advanced``（高级分析）/
``tab_performance``（绩效）/ ``tab1_backtest``（回测）—— 共 22 处裸表格清零，
只纳入**静态**零命中守卫（不做 AppTest 渲染，避免把重页拖进单测）。
全站唯一配色语义：涨/正/流入 = 红 ``#E4393F``；跌/负/流出 = 绿 ``#2E9E44``。
"""
from __future__ import annotations

import ast
import importlib
import sys
from pathlib import Path

import pandas as pd
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

_PILOT_PAGES = [
    # ── 首批 4 页（P1-B 试点，含 AppTest 真实渲染） ──
    "tabs/tab_home.py",
    "tabs/tab_screener.py",
    "tabs/tab5_market_rank.py",
    "tabs/tab9_lhb.py",
    # ── M19-A/B/C 扩面 4 页（22 处裸 st.dataframe 清零；静态守卫，无渲染用例） ──
    "tabs/tab_workflow.py",
    "tabs/tab16_advanced.py",
    "tabs/tab_performance.py",
    "tabs/tab1_backtest.py",
]

# 🔴 AppTest 驱动脚本在**本进程内**执行，其 ``module.attr = fake`` 形式的打桩
#    （tab5 / tab9 的数据源替换）**不会自动还原**，会污染同一进程里之后运行的
#    测试。实测后果：``tests/test_zt_pool_db_contract.py`` 8 例变红，报
#    ``TypeError: _fake_zt_pool() got an unexpected keyword argument 'date'``
#    （``tabs/tab9_lhb.py:174 / :318`` 是函数内惰性导入，取到被替换后的模块属性）。
#    本 fixture 在每个用例**前快照、后逐一还原**这些模块级属性，堵住跨文件污染。
_PATCH_TARGETS = [
    ("data.zt_pool", ("get_zt_pool", "get_zt_strong", "get_zt_summary", "get_zt_broken")),
    ("tabs.tab9_lhb", ("get_lhb_daily", "get_lhb_seat_detail")),
    ("tabs.tab5_market_rank", ("get_fund_flow_data",)),
]


@pytest.fixture(autouse=True)
def _restore_patched_modules():
    """防 AppTest 驱动的模块级打桩泄漏到其它测试文件（跨文件污染）。"""
    saved = []
    for mod_name, names in _PATCH_TARGETS:
        mod = importlib.import_module(mod_name)
        for n in names:
            if hasattr(mod, n):
                saved.append((mod, n, getattr(mod, n)))
    yield
    for mod, n, original in saved:
        setattr(mod, n, original)


# ───────────────────────── 工具：源码静态计数 ─────────────────────────

def _count_bare_dataframe(source: str) -> int:
    """统计源码里裸 ``st.dataframe(...)`` 调用点数量（AST；``x.dataframe`` 不算）。"""
    n = 0
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "dataframe":
                v = node.func.value
                if isinstance(v, ast.Name) and v.id == "st":
                    n += 1
    return n


def _count_render_table_calls(source: str) -> int:
    """统计源码里 ``render_table(...)`` 调用点数量（AST）。"""
    n = 0
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Name) and f.id == "render_table":
                n += 1
    return n


# ───────────────────────── 1. 色值语义（防写反） ─────────────────────────

def test_color_semantics_up_red_down_green():
    """涨=红 #E4393F / 跌=绿 #2E9E44；零与非法值不着色。"""
    from ui.theme import UP, DOWN
    from utils import sign_color

    assert UP == "#E4393F", f"涨/正 应为红 #E4393F，实际 {UP!r}"
    assert DOWN == "#2E9E44", f"跌/负 应为绿 #2E9E44，实际 {DOWN!r}"
    assert sign_color(1.0) == "#E4393F"
    assert sign_color(0.01) == "#E4393F"
    assert sign_color(-1.0) == "#2E9E44"
    assert sign_color(-0.01) == "#2E9E44"
    assert sign_color(0) == ""
    assert sign_color(float("nan")) == ""
    assert sign_color(None) == ""


def test_style_pct_col_applies_red_green():
    """``style_pct_col`` 必须把红/绿 token 真的写进「正 / 负」单元格的 CSS。"""
    from utils import style_pct_col

    df = pd.DataFrame({"涨跌幅(%)": [1.5, -2.0, 0.0]})
    styled = style_pct_col(df.style, "涨跌幅(%)")
    ctx = getattr(styled._compute(), "ctx", {})
    assert ctx, "Styler 未产生任何样式（着色逻辑失效）"
    pos = str(ctx.get((0, 0)))
    neg = str(ctx.get((1, 0)))
    assert "#E4393F" in pos, f"正收益单元格未取到红 #E4393F：{pos!r}"
    assert "#2E9E44" in neg, f"负收益单元格未取到绿 #2E9E44：{neg!r}"


# ───────────────────────── 2. 试点页零裸 st.dataframe ─────────────────────────

@pytest.mark.parametrize("rel", _PILOT_PAGES)
def test_no_bare_dataframe_in_pilot_pages(rel):
    """4 个试点页不得再有裸 ``st.dataframe(...)``（全部收敛到 ``render_table``）。"""
    src = (_ROOT / rel).read_text(encoding="utf-8")
    assert _count_bare_dataframe(src) == 0, f"{rel} 仍存在裸 st.dataframe 调用"


def test_counter_has_falsification_power():
    """计数函数必须真能发现 st.dataframe（否则上面的「零命中」是空断言）。"""
    synthetic = "import streamlit as st\nst.dataframe(df)\nst.dataframe(df2)\n"
    assert _count_bare_dataframe(synthetic) == 2


# ───────────────────────── 3. 回归：既有 render_table 调用点 ─────────────────────────

@pytest.mark.parametrize("rel", ["tabs/tab_home.py", "tabs/tab_watchlist.py"])
def test_home_watchlist_use_render_table(rel):
    """``tab_home`` / ``tab_watchlist`` 的既有 ``render_table`` 调用点必须还在。"""
    src = (_ROOT / rel).read_text(encoding="utf-8")
    assert _count_render_table_calls(src) >= 1, f"{rel} 未见 render_table 调用（被回退？）"


_RENDER_TABLE_DRIVER = """\
import os, sys
sys.path.insert(0, r'__ROOT__')
os.chdir(r'__ROOT__')
import pandas as pd
from utils import render_table
df = pd.DataFrame({'代码': ['600000', '000001'], '名称': ['浦发银行', '平安银行'],
                   '最新价': [10.5, 12.3], '涨跌幅(%)': [1.2, -0.8],
                   '换手率(%)': [1.1, 2.2]})
# 形态 1（tab_home 既有）：pct + num
render_table(df, pct_cols=['涨跌幅(%)'], num_cols=['最新价'], color_sign=True)
# 形态 2（tab_watchlist 既有）：pct + num + color_sign
render_table(df, pct_cols=['涨跌幅(%)'], num_cols=['最新价'], color_sign=True)
# 形态 3（新增能力）：percent + progress
render_table(df, pct_cols=['涨跌幅(%)'], percent_cols=['换手率(%)'],
             progress_cols=[], color_sign=True)
"""


def test_render_table_callpoints_runnable(tmp_path):
    """最小可跑：既有 kwargs 形态的 ``render_table`` 真的能渲染出表格（不抛异常）。"""
    AppTest = _apptest_or_skip()
    driver = tmp_path / "_drive_render_table.py"
    driver.write_text(_RENDER_TABLE_DRIVER.replace("__ROOT__", str(_ROOT)), encoding="utf-8")
    at = AppTest.from_file(str(driver), default_timeout=_APPTEST_TIMEOUT)
    at.run()
    assert len(at.exception) == 0, f"render_table 渲染抛异常：{at.exception}"
    assert len(at.dataframe) >= 3, "未渲染出预期的 3 张表"


# ───────────────────────── 4. AppTest 真实渲染 4 个试点页 ─────────────────────────

# 🔴 AppTest 的 default_timeout 默认只有 3s。试点页里 ``tab_home`` 在**数据库可达时**
#    会真读库（数据新鲜度 / 今日资金 / 自选），远超 3s；只有在「库被其它进程独占、
#    读库立即抛错」的巧合下才恰好通过 —— 实测库空闲时 test_pilot_home_renders 报
#    ``RuntimeError: AppTest script run timed out after 3(s)``。
#    ⇒ 显式放宽超时，避免「因环境巧合而绿」的假绿测试。
_APPTEST_TIMEOUT = 60.0


def test_apptest_calls_set_explicit_timeout():
    """本文件每一处 ``AppTest.from_file`` 都必须显式传 ``default_timeout``。

    证伪点：去掉任一处的 ``default_timeout=_APPTEST_TIMEOUT`` → 红。
    （框架默认 3s，会让本文件在全量套件下超时 —— 这是实测过的「假绿」陷阱：
    库被独占时读库立即失败恰好跑得完，库空闲时反而红。）
    """
    src = (_ROOT / "tests" / "test_ui_table_landing.py").read_text(encoding="utf-8")
    offenders = []
    for node in ast.walk(ast.parse(src)):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "from_file"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "AppTest"):
            if not any(k.arg == "default_timeout" for k in node.keywords):
                offenders.append(node.lineno)
    assert not offenders, (
        f"AppTest.from_file 未显式设 default_timeout（默认 3s 会假绿）: 行 {offenders}")


def _apptest_or_skip():
    """取 AppTest（streamlit.testing 不可用则精确 skip，不静默 pass）。"""
    try:
        from streamlit.testing.v1 import AppTest
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"streamlit.testing 不可用：{e}")
    return AppTest


def _markdown_text(at) -> str:
    return " ".join(str(getattr(m, "value", "")) for m in at.markdown)


def test_pilot_home_renders(tmp_path):
    """``tab_home`` 真实渲染：不抛异常，且页头「今日概览」出现。"""
    AppTest = _apptest_or_skip()
    driver = tmp_path / "_drive_home.py"
    driver.write_text(
        "import os, sys\n"
        f"sys.path.insert(0, r'{_ROOT}')\n"
        f"os.chdir(r'{_ROOT}')\n"
        "import tabs.tab_home as th\n"
        "th.render()\n",
        encoding="utf-8",
    )
    at = AppTest.from_file(str(driver), default_timeout=_APPTEST_TIMEOUT)
    at.run()
    assert len(at.exception) == 0, f"tab_home.render() 抛异常：{at.exception}"
    assert "今日概览" in _markdown_text(at), "页头「今日概览」未渲染"


def test_pilot_screener_renders(monkeypatch):
    """``tab_screener`` 真实渲染（离线快照驱动顺势榜）：页头 + 表格都在。"""
    AppTest = _apptest_or_skip()
    cache = _ROOT / "data_cache" / "_combined_cache.csv"
    if not cache.exists():
        pytest.skip(f"缺少离线快照 {cache}，无法验证渲染路径（不伪造数据）")

    monkeypatch.setenv("SCREEN_MODE", "trend")
    at = AppTest.from_file(str(_ROOT / "tests" / "_apptest_screener_score_page.py"),
                           default_timeout=_APPTEST_TIMEOUT)
    at.run()
    assert len(at.exception) == 0, f"tab_screener.render() 抛异常：{at.exception}"
    assert len(at.dataframe) >= 1, "榜单未渲染出表格（疑似静默跳过）"
    assert "智能选股" in _markdown_text(at), "页头「智能选股」未渲染"
    headers = " ".join(str(getattr(s, "value", "")) for s in at.subheader)
    assert "顺势榜" in headers, f"未渲染「顺势榜」标题：{headers!r}"


_MARKET_RANK_DRIVER = """\
import os, sys
sys.path.insert(0, r'__ROOT__')
os.chdir(r'__ROOT__')
import pandas as pd
import streamlit as st
import tabs.tab5_market_rank as t5

def _fake_fund_flow():
    return pd.DataFrame({
        'code': ['600000', '000001', '300750'],
        'name': ['浦发银行', '平安银行', '宁德时代'],
        'price': [10.50, 12.30, 180.20],
        'pct_change': [1.23, -0.85, 2.10],
        'turnover': [1.2e8, 3.4e8, 9.9e8],
        'turnover_rate': [1.10, 2.20, 3.30],
        'main_capital': [5.5e7, -2.2e7, 8.8e7],
        'capital_inflow': [1.0e8, 1.1e8, 2.0e8],
        'capital_outflow': [4.5e7, 1.32e8, 1.12e8],
    })

t5.get_fund_flow_data = _fake_fund_flow
st.session_state['_fund_flow_date'] = '2026-10-16'
t5.render()
"""


def test_pilot_market_rank_renders(tmp_path):
    """``tab5_market_rank`` 真实渲染（离线造数，patch 数据源）：页头 + 资金排名表都在。"""
    AppTest = _apptest_or_skip()
    driver = tmp_path / "_drive_market_rank.py"
    driver.write_text(_MARKET_RANK_DRIVER.replace("__ROOT__", str(_ROOT)), encoding="utf-8")
    at = AppTest.from_file(str(driver), default_timeout=_APPTEST_TIMEOUT)
    at.run()
    assert len(at.exception) == 0, f"tab5_market_rank.render() 抛异常：{at.exception}"
    assert len(at.dataframe) >= 1, "资金排名表未渲染（疑似静默跳过）"
    assert "资金排名" in _markdown_text(at), "页头「资金排名」未渲染"
    assert "数据截止 2026-10-16" in _markdown_text(at), "页头未带数据截止徽标"


_LHB_DRIVER = """\
import os, sys
sys.path.insert(0, r'__ROOT__')
os.chdir(r'__ROOT__')
import pandas as pd
import data.zt_pool as zp
import tabs.tab9_lhb as t9

def _fake_lhb_daily(date=None, force_refresh=False):
    return pd.DataFrame({
        'code': ['600000'], 'name': ['浦发银行'], 'close': [10.50],
        'pct_change': [9.98], 'onboard_days': [1], 'buy_seat_count': [3],
        'sell_seat_count': [2], 'reason': ['日涨幅偏离值达7%'],
        'turnover': [1.2e8], 'net_buy': [3.3e7], 'inst_buy': [1.0e7],
        'inst_sell': [5.0e6], 'accum_buy': [4.4e7], 'accum_sell': [1.1e7],
    })

def _fake_seat(code, date=None, force_refresh=False):
    return pd.DataFrame({
        'side': ['买入', '卖出'], 'seat_name': ['机构专用', '某营业部'],
        'buy_amount': [1.0e7, 2.0e6], 'sell_amount': [5.0e6, 3.0e6],
        'net_amount': [5.0e6, -1.0e6],
    })

def _fake_zt_pool(force_refresh=False):
    return pd.DataFrame({
        'code': ['600000'], 'name': ['浦发银行'], 'price': [10.50],
        'pct_change': [9.98], 'turnover_rate': [3.3], 'first_zt_time': ['093000'],
        'seal_fund_val': [8.8e7], 'break_count': [0], 'industry': ['银行'],
    })

def _fake_zt_strong(force_refresh=False):
    return pd.DataFrame({
        'code': ['600000'], 'name': ['浦发银行'], 'price': [10.50],
        'pct_change': [9.98], 'turnover_rate': [3.3], 'consecutive_days': [2],
        'industry': ['银行'],
    })

def _fake_zt_summary(force_refresh=False):
    return {'zt_count': 1, 'broken_count': 0, 'strong_count': 1, 'broken_rate': 0.0,
            'board_distribution': {1: 1}, 'top_industries': {'银行': 1}}

def _fake_zt_broken(force_refresh=False):
    return pd.DataFrame({
        'code': ['600000'], 'name': ['浦发银行'], 'price': [10.50],
        'pct_change': [4.5], 'turnover_rate': [5.5], 'break_count': [2],
        'industry': ['银行'], 'turnover': [6.6e8],
    })

t9.get_lhb_daily = _fake_lhb_daily
t9.get_lhb_seat_detail = _fake_seat
zp.get_zt_pool = _fake_zt_pool
zp.get_zt_strong = _fake_zt_strong
zp.get_zt_summary = _fake_zt_summary
zp.get_zt_broken = _fake_zt_broken
t9.render()
"""


def test_pilot_lhb_renders(tmp_path):
    """``tab9_lhb`` 真实渲染（离线造数，patch 数据源）：页头 + 多张表都渲染。"""
    AppTest = _apptest_or_skip()
    driver = tmp_path / "_drive_lhb.py"
    driver.write_text(_LHB_DRIVER.replace("__ROOT__", str(_ROOT)), encoding="utf-8")
    at = AppTest.from_file(str(driver), default_timeout=_APPTEST_TIMEOUT)
    at.run()
    assert len(at.exception) == 0, f"tab9_lhb.render() 抛异常：{at.exception}"
    assert len(at.dataframe) >= 3, f"龙虎榜/席位/涨停表未全部渲染：{len(at.dataframe)} 张"
    assert "龙虎榜" in _markdown_text(at), "页头「龙虎榜 & 涨停板」未渲染"


if __name__ == "__main__":  # pragma: no cover - 手动自检入口
    raise SystemExit(pytest.main([__file__, "-q"]))
