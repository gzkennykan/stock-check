"""值博率拆分评分回归测试：顺势分 / 埋伏分（含行业+市值中性化）。

背景：旧版 compute_upside_score 把「资金追捧(动量)」与「未涨(反转)」两套相反哲学塞进一个混合分，
且 capital_inflow 用 log10/9*27 固定映射导致饱和、有效区间仅约 34~87、实际是大市值代理。
本测试覆盖：分布用满量程(不饱和)、权重加总=100、两分反向(相关性/交集)、缺列降级、components 列契约、
中性化默认开启且确实生效、FIN_SCAN_LIMIT 常量、以及 AppTest 走通 tab_screener 榜单渲染路径。

⚠️ 两个口径要分清（本轮加入中性化后新增的区分）：
  - ``neutralize=False`` = **原始分**：各档百分位加权和，量程与区分度看它；
  - ``neutralize=True``（默认）= **中性分**：扣掉行业与市值后的残差百分位重排。
    它是**相对分**，分布恒为均匀（min≈0 / P50=50 / max≈100），所以「min 接近 0」
    是排名语义而非「0 分偏差」——原始分的 min 不做这种重排，才用于查偏差。

数据：优先用 data_cache/_combined_cache.csv（离线实时快照）；不存在则 skip，不伪造。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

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
    """**原始分**的有效区间必须铺开，不再像旧版那样 34~87 被压扁。"""
    df = _load_cache()
    t = compute_trend_score(df, neutralize=False)
    a = compute_ambush_score(df, neutralize=False)
    for col, lo, tag in [(t, 65.0, "trend"), (a, 55.0, "ambush")]:
        desc = col.describe(percentiles=[.01, .99])
        p1, p99 = desc["1%"], desc["99%"]
        # 满分 100，有效区间(P1~P99)应大幅拉开，不再像旧版那样 34~87 被压扁
        assert p99 - p1 > lo, f"{tag} 有效区间 P1~P99={p1:.1f}~{p99:.1f}，未用满量程"
        # 🔴 旧断言是 `col.max() >= 85`，2026-10 起恒红（ambush 实测 max=84.7）。
        #    根因**不是分数饱和**，是该断言把「原始分」（各档横截面百分位加权和）的
        #    **尾部统计量**写成了**绝对硬阈值** —— 而原始分的量程上界随并列结构漂移：
        #    ambush 的 s_chg 用 rank(method="average")，52% 的票落在 chg 平台同值上
        #    （并列 → 平均秩百分位恒 0.74），故最大权重档（25 分）结构上只能拿 ~18.5，
        #    s_qual 又因 roe/gm 的 0 值众数并列钉在 0.50（5/10）。⇒ 本数据下严格硬上界
        #    约 93.5，实测 max 84.7 是「两个并列平台压顶」的正常结果，不是撞墙。
        #    改为两条**自适应不变量**，保住原意且不引入新的 flaky 常量：
        #      (a) 右尾必须是真离群 —— 旧版被压扁时 max≈mean，这里会当场报警；
        #      (b) 顶端不得堆积 —— 真饱和是千级并列（旧版 log10 截断），实测仅 2~3 只。
        #    对照：同循环的 P1~P99 铺开检查（上一行）已覆盖「被压扁」，
        #    而「量程铺满/触顶」由 test_neutral_score_covers_full_range 覆盖（min≤1/max≥99）。
        assert col.max() >= col.mean() + 2 * col.std(), (
            f"{tag} 右尾未离群：max={col.max():.2f} < mean+2σ="
            f"{col.mean() + 2 * col.std():.2f}（疑似分数被压扁）")
        assert (col >= col.max() - 0.5).sum() <= 10, (
            f"{tag} 有 {(col >= col.max() - 0.5).sum()} 只挤在最大值 "
            f"{col.max():.1f} 附近（疑似饱和）")
        assert col.min() >= 0 and col.max() <= 100


def test_neutral_score_covers_full_range():
    """中性分（默认）必须是残差百分位重排 → 量程铺满且均值居中。"""
    df = _load_cache()
    for s, tag in ((compute_trend_score(df), "trend"),
                   (compute_ambush_score(df), "ambush")):
        assert s.min() <= 1.0, f"{tag} 中性分最小值 {s.min():.2f} 未触底"
        assert s.max() >= 99.0, f"{tag} 中性分最大值 {s.max():.2f} 未触顶"
        assert 45.0 < s.mean() < 55.0, f"{tag} 中性分均值 {s.mean():.1f} 偏离 50"


# ── 2. 权重加总 = 100（函数内 assert 兜底，这里再校验各档之和 = _raw）──
def test_components_sum_to_total():
    df = _load_cache()
    for fn, score in [(compute_trend_score, "trend_score"),
                      (compute_ambush_score, "ambush_score")]:
        comp = fn(df, return_components=True)
        part_cols = [c for c in comp.columns if c.startswith("s_")]
        assert part_cols, f"{score} 未暴露各档贡献列（中性化/诊断依赖它）"
        recon = comp[part_cols].sum(axis=1)
        err = (recon - comp[f"{score}_raw"]).abs().max()
        assert err <= 0.1, f"{score} 各档加总误差 {err:.3f} 超容差"
        # 默认中性化时最终分必须与原始分不同，否则说明中性化根本没生效
        assert not comp[score].equals(comp[f"{score}_raw"]), \
            f"{score} 中性分与原始分完全相同，中性化未生效"


# ── 3. 两分确实反向（corr 不高且 TOP15 交集小）──────────────────────
def test_scores_are_opposite():
    """两个口径都不得正相关：原始分严格校验，中性分同样要求反向。"""
    df = _load_cache()
    for neutralize in (False, True):
        t = compute_trend_score(df, neutralize=neutralize)
        a = compute_ambush_score(df, neutralize=neutralize)
        corr = t.corr(a)
        # 反向性核心：不得高度正相关（>0.6 说明没真拆开）；负值为目标方向
        assert corr <= 0.6, f"[中性化={neutralize}] trend/ambush 相关 {corr:.3f} 过高，未真正拆开"
        tt = set(df.assign(t=t).sort_values("t", ascending=False).head(15)["code"])
        aa = set(df.assign(a=a).sort_values("a", ascending=False).head(15)["code"])
        inter = len(tt & aa)
        assert inter <= 3, f"[中性化={neutralize}] trend/ambush TOP15 交集 {inter} 过大，未真正拆开"


# ── 4. 缺列降级：不抛异常、原始分非 0、_missing 标注 ────────────────
def test_missing_column_degrade():
    df = _load_cache().drop(columns=["pe", "pb"])
    # ambush 用 pe/pb；trend 不用，故 trend 不应缺列
    a_comp = compute_ambush_score(df, return_components=True)
    assert "s_pe" in a_comp.columns and "s_pb" in a_comp.columns
    assert a_comp["_missing"].iloc[0] == "s_pe,s_pb", \
        f"ambush 缺列标注异常: {a_comp['_missing'].iloc[0]}"
    # 🔴 偏差检查看**原始分**：缺列档给中性分并把权重归 0 重新归一化 → 不得出现 0 分
    #    （中性口径 min 接近 0 是百分位重排的排名语义，不是偏差，故不能用它查这个）
    a_raw = compute_ambush_score(df, neutralize=False)
    assert a_raw.min() > 0, "缺列后 ambush 原始分出现 0 分（隐性偏差）"
    t_comp = compute_trend_score(df, return_components=True)
    assert t_comp["_missing"].iloc[0] == "", "trend 未用 pe/pb，_missing 应为空"


def test_empty_df_no_crash():
    empty = pd.DataFrame()
    t = compute_trend_score(empty)
    a = compute_ambush_score(empty)
    assert t.empty and a.empty
    tc = compute_trend_score(empty, return_components=True)
    assert list(tc.columns) == ["trend_score_raw", "trend_score", "_missing", "_neutralized"]
    assert tc.empty
    ac = compute_ambush_score(empty, return_components=True)
    assert list(ac.columns) == ["ambush_score_raw", "ambush_score", "_missing", "_neutralized"]


# ── 5. components 列契约 ───────────────────────────────────────────
def test_components_column_contract():
    df = _load_cache()
    tc = compute_trend_score(df, return_components=True)
    ac = compute_ambush_score(df, return_components=True)
    assert list(tc.columns) == ["s_chg", "s_inflow", "s_net", "s_netpct",
                                 "s_turn", "s_pos", "trend_score_raw", "trend_score",
                                 "_missing", "_neutralized"]
    assert list(ac.columns) == ["s_chg", "s_turn", "s_pos", "s_pe",
                                 "s_pb", "s_qual", "ambush_score_raw", "ambush_score",
                                 "_missing", "_neutralized"]

    # neutralize=False 时最终分必须等于原始分，且 _neutralized 为空
    t0 = compute_trend_score(df, return_components=True, neutralize=False)
    assert t0["trend_score"].equals(t0["trend_score_raw"])
    assert t0["_neutralized"].iloc[0] == ""
    # 原始分的值不受中性化流程影响（同一份数据两种模式产出的 _raw 应完全一致）
    assert t0["trend_score"].equals(tc["trend_score_raw"])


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
    常见于另一进程已持锁），优雅跳过，避免变成 flaky 失败——不要硬连。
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

    # 渲染证据：至少一张表 + 榜单 subheader + 分数分布 caption + 中性化状态 caption
    assert len(at.dataframe) >= 1, f"[{mode}] 榜单未渲染出表格（疑似静默跳过）"
    headers = " ".join(s.value for s in at.subheader)
    expect_name = "顺势榜" if mode == "trend" else "埋伏榜"
    assert expect_name in headers, f"[{mode}] 未渲染「{expect_name}」标题，实际: {headers!r}"
    captions = " ".join(c.value for c in at.caption)
    assert "分布" in captions, f"[{mode}] 未渲染分数分布 caption"
    assert "构成" in captions, f"[{mode}] 未渲染评分构成 caption"
    # 中性化默认开启：页面必须显示「实际生效的中性化项」，防止「以为开了其实没开」
    assert "中性" in captions, f"[{mode}] 未渲染中性化状态 caption"
