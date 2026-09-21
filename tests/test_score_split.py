"""值博率拆分评分回归测试：顺势分 / 埋伏分。

背景：旧版 compute_upside_score 把「资金追捧(动量)」与「未涨(反转)」两套相反哲学塞进一个混合分，
且 capital_inflow 用 log10/9*27 固定映射导致饱和、有效区间仅约 34~87、实际是大市值代理。
本测试覆盖：分布用满量程(不饱和)、权重加总=100、两分反向(相关性/交集)、缺列降级、components 列契约、
FIN_SCAN_LIMIT 常量、以及 AppTest 走通 tab_screener 顺势榜渲染路径。

数据：优先用 data_cache/_combined_cache.csv（离线实时快照）；不存在则 skip，不伪造。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import numpy as np
import pandas as pd
import pytest

from data.factors import (
    compute_trend_score,
    compute_ambush_score,
    compute_upside_score,
)
from tabs.tab_screener import FIN_SCAN_LIMIT


def _load_cache() -> pd.DataFrame:
    p = os.path.join(_ROOT, "data_cache", "_combined_cache.csv")
    if not os.path.exists(p):
        pytest.skip("离线缓存 data_cache/_combined_cache.csv 不存在，跳过（不伪造数据）")
    df = pd.read_csv(p)
    if "name" in df.columns:
        df = df[~df["name"].astype(str).str.contains("ST|退")]
    return df


# ── 1. 分布用满量程（回应旧版有效区间只有 34~87 / 饱和）──────────────
def test_distribution_uses_full_range():
    df = _load_cache()
    t = compute_trend_score(df)
    a = compute_ambush_score(df)
    for col, lo, tag in [(t, 65.0, "trend"), (a, 55.0, "ambush")]:
        desc = col.describe(percentiles=[.01, .99])
        p1, p99 = desc["1%"], desc["99%"]
        # 满分 100，有效区间(P1~P99)应大幅拉开，不再像旧版那样 34~87 被压扁
        assert p99 - p1 > lo, f"{tag} 有效区间 P1~P99={p1:.1f}~{p99:.1f}，未用满量程"
        assert col.max() >= 85, f"{tag} 最大值 {col.max():.1f} 偏低（疑似饱和）"
        assert col.min() >= 0 and col.max() <= 100


# ── 2. 权重加总 = 100（函数内 assert 兜底，这里再校验总分=各档之和）──
def test_components_sum_to_total():
    df = _load_cache()
    for fn, score in [(compute_trend_score, "trend_score"),
                      (compute_ambush_score, "ambush_score")]:
        comp = fn(df, return_components=True)
        comp_cols = [c for c in comp.columns if c not in (score, "_missing")]
        recon = comp[comp_cols].sum(axis=1)
        err = (recon - comp[score]).abs().max()
        assert err <= 0.1, f"{score} 各档加总误差 {err:.3f} 超容差"


# ── 3. 两分确实反向（corr 不高且 TOP15 交集小）──────────────────────
def test_scores_are_opposite():
    df = _load_cache()
    t = compute_trend_score(df)
    a = compute_ambush_score(df)
    corr = t.corr(a)
    # 反向性核心：不得高度正相关（>0.6 说明没真拆开）；负值为目标方向
    assert corr <= 0.6, f"trend/ambush 相关 {corr:.3f} 过高，未真正拆开"
    tt = set(df.assign(t=t).sort_values("t", ascending=False).head(15)["code"])
    aa = set(df.assign(a=a).sort_values("a", ascending=False).head(15)["code"])
    inter = len(tt & aa)
    assert inter <= 3, f"trend/ambush TOP15 交集 {inter} 过大，未真正拆开"


# ── 4. 缺列降级：不抛异常、分数非 0、_missing 标注 ──────────────────
def test_missing_column_degrade():
    df = _load_cache().drop(columns=["pe", "pb"])
    # ambush 用 pe/pb；trend 不用，故 trend 不应缺列
    a_comp = compute_ambush_score(df, return_components=True)
    assert "s_pe" in a_comp.columns and "s_pb" in a_comp.columns
    assert a_comp["_missing"].iloc[0] == "s_pe,s_pb", f"ambush 缺列标注异常: {a_comp['_missing'].iloc[0]}"
    a = compute_ambush_score(df)
    assert a.min() > 0, "缺列后 ambush 出现 0 分（隐性偏差）"
    t_comp = compute_trend_score(df, return_components=True)
    assert t_comp["_missing"].iloc[0] == "", "trend 未用 pe/pb，_missing 应为空"


def test_empty_df_no_crash():
    empty = pd.DataFrame()
    t = compute_trend_score(empty)
    a = compute_ambush_score(empty)
    assert t.empty and a.empty
    tc = compute_trend_score(empty, return_components=True)
    assert list(tc.columns) == ["trend_score", "_missing"]


# ── 5. components 列契约 ───────────────────────────────────────────
def test_components_column_contract():
    df = _load_cache()
    tc = compute_trend_score(df, return_components=True)
    ac = compute_ambush_score(df, return_components=True)
    assert list(tc.columns) == ["s_chg", "s_inflow", "s_net", "s_netpct",
                                 "s_turn", "s_pos", "trend_score", "_missing"]
    assert list(ac.columns) == ["s_chg", "s_turn", "s_pos", "s_pe",
                                 "s_pb", "s_qual", "ambush_score", "_missing"]


# ── 6. 兼容别名仍可用（不破坏 data/screener.py 的 smart_screen 旧分支）──
def test_upside_score_alias_works():
    df = _load_cache()
    u = compute_upside_score(df)
    assert hasattr(u, "iloc") and len(u) == len(df)
    assert 30 < u.mean() < 95  # 旧分均值约 62， sanity


# ── 7. P0-6 相关常量 ───────────────────────────────────────────────
def test_fin_scan_limit_constant():
    assert FIN_SCAN_LIMIT == 500


# ── 9. 反向回归：compute_composite_ranking 不再因同名遮蔽而崩 ──────
def test_compute_composite_ranking_runs():
    """compute_composite_ranking 应跑通（不抛异常）、返回含 trend_score 列的 DataFrame。

    ⚠️ 依赖数据库 daily_kline。若数据库被其它进程独占（IOException / ConnectionException，
    常见于其它 worker 已持锁），优雅跳过，避免变成 flaky 失败——不要硬连。
    注意：统一走 get_connection()，不要自己先开 read_only=True 又调 get_connection()
    （后者固定 read_only=False，会抛 ConnectionException）。
    """
    try:
        from data.factors import compute_composite_ranking
        r = compute_composite_ranking()
    except Exception as e:  # 库被占用 → 跳过
        msg = str(e)
        if ("另一个程序正在使用" in msg or "in use" in msg.lower()
                or type(e).__name__ in ("IOException", "ConnectionException")):
            pytest.skip(f"DB 被占用，跳过端到端：{type(e).__name__}: {e}")
        raise
    assert r is not None
    if r.empty:
        pytest.skip("daily_kline 无数据，跳过非空断言（属数据问题非代码缺陷）")
    assert "trend_score" in r.columns, f"缺少 trend_score 列: {list(r.columns)}"


# ── 8. AppTest 走通 tab_screener 两个新榜渲染路径（离线、不伪造数据）──
@pytest.mark.parametrize("mode", ["trend", "ambush"])
def test_screener_score_mode_app(monkeypatch, mode):
    try:
        from streamlit.testing.v1 import AppTest
    except Exception as e:  # streamlit 版本过低则跳过
        pytest.skip(f"streamlit.testing 不可用: {e}")

    # 🔴 不能只断言「没抛异常」：页面在快照缺失时会把整段渲染包在 if 里静默跳过，
    #    那样 len(at.exception)==0 恒成立 —— 橡胶图章。所以显式要求快照存在，
    #    并要求榜单**真的渲染出了内容**。
    cache = os.path.join(_ROOT, "data_cache", "_combined_cache.csv")
    if not os.path.exists(cache):
        pytest.skip(f"缺少离线快照 {cache}，无法验证渲染路径（不伪造数据）")

    monkeypatch.setenv("SCREEN_MODE", mode)
    at = AppTest.from_file(os.path.join(_ROOT, "tests", "_apptest_screener_score_page.py"))
    at.run()
    assert len(at.exception) == 0, f"[{mode}] AppTest 抛异常: {at.exception}"

    # 渲染证据：至少一张表 + 榜单 subheader + 分数分布 caption
    assert len(at.dataframe) >= 1, f"[{mode}] 榜单未渲染出表格（疑似静默跳过）"
    headers = " ".join(s.value for s in at.subheader)
    expect_name = "顺势榜" if mode == "trend" else "埋伏榜"
    assert expect_name in headers, f"[{mode}] 未渲染「{expect_name}」标题，实际: {headers!r}"
    captions = " ".join(c.value for c in at.caption)
    assert "分布" in captions, f"[{mode}] 未渲染分数分布 caption"
    assert "构成" in captions, f"[{mode}] 未渲染评分构成 caption"

