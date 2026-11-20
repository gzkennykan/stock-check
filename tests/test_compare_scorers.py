"""守卫：排序函数 A/B 工具（tools/compare_scorers.py）。

🔴 证伪力（逐条实测过）
* ``pct_rank`` 改成长度错位 / 把 NaN 当 0 参与排名 → 用例 1 红。
* ``nonoverlap_t`` 退回「全样本 t」（不做 ``[::every]``）→ 用例 2 红。
* ``daily_top`` 排序方向写反（升序）→ 用例 3 红。
* ``_expanding_z`` 去掉 -inf→NaN 的兜底 → 用例 4 红（会得到 +inf 抢榜首的假信号）。
* 模块 docstring 丢掉「基准要流动性匹配 / 长持有期要非重叠」两条 → 用例 5 红。
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tools.compare_scorers import (
    _expanding_z,
    _mean1,
    daily_top,
    nonoverlap_t,
    pct_rank,
)


def test_pct_rank_matches_pandas_and_keeps_nan():
    """截面分位必须与 ``pandas.rank(pct=True)`` 一致，且 NaN 不能当 0 名次。

    取量比分位的口径就是它（``vr_pct <= 0.80``），差一点点就会多剔/少剔一批票。
    """
    col = np.array([0.5, 0.9, 0.7, np.nan, 1.2])
    got = pct_rank(col)
    want = pd.Series(col).rank(pct=True).to_numpy()
    assert np.isnan(got[3]) and np.isnan(want[3])
    ok = ~np.isnan(want)
    np.testing.assert_allclose(got[ok], want[ok], rtol=0, atol=1e-12)
    assert got[4] == 1.0, "最大值必须拿到 1.0（否则 <=0.80 的边界判断会漂）"


def test_nonoverlap_t_differs_from_naive_and_is_honest():
    """非重叠抽样必须真的抽稀：n 从 5 变 3，t 跟着变。

    H20 的日频序列高度自相关，直接用全样本 t 会把显著性吹大（实测同一组数据
    +1.36 vs -1.31，符号都能翻）。
    """
    s = pd.Series(np.arange(1.0, 11.0))          # 1..10（百分点）
    m1, t1, n1 = nonoverlap_t(s, every=1)
    m2, t2, n2 = nonoverlap_t(s, every=2)
    assert n1 == 10 and n2 == 5, (n1, n2)
    assert abs(m1 - 5.5) < 1e-9, m1
    assert abs(m2 - 5.0) < 1e-9, m2
    assert t1 > t2, f"抽稀后 t 应变小: t1={t1:.3f}, t2={t2:.3f}"
    assert abs(t2 - 3.5355) < 1e-3, t2


def test_daily_top_picks_highest_score_per_day():
    """按分数**降序**取前 N；排序写反就变成「每天买最差的那几只」。

    H20：day1 取 A(+3%)/B(+1%) → +2%；day2 只有 C(-2%) → -2%。
    """
    df = pd.DataFrame({
        "d": ["2026-01-05"] * 3 + ["2026-01-06"] * 2,
        "ex20": [0.03, 0.01, -0.05, -0.02, 0.00],
        "sc": [9.0, 8.0, 1.0, -3.0, -1.0],
    })
    got = daily_top(df, "ex20", "sc", 2)
    assert abs(got.loc["2026-01-05"] - 0.02) < 1e-12, got.to_dict()
    # day2 取分最高的两个：C(-2%)/E(0%) ⇒ -1%
    assert abs(got.loc["2026-01-06"] - (-0.01)) < 1e-12, got.to_dict()


def test_expanding_z_never_returns_inf():
    """expanding z 不可计算处必须是 NaN，不能留 -inf。

    🔴 这类实验经常出现 ``-z(prev_gain)`` 这样的翻向写法：若留着 -inf，
    取负就变 +inf 直接抢到榜首，凭空造出一个「最强排序」。
    """
    z = _expanding_z(np.array([0.05] * 5))       # 前 20 根不足 → 全程不可算
    assert np.all(np.isnan(z)), z
    z2 = _expanding_z(np.arange(1.0, 31.0))
    assert np.isfinite(z2).any()
    assert not np.isinf(z2).any(), "z 里出现 inf ⇒ 翻向打分会被污染"


def test_mean1_requires_min_named_sample():
    """基准截面样本不足时返回 NaN，不能拿几票的均值当基准。"""
    col = np.array([0.01, 0.02, np.nan])
    assert np.isnan(_mean1(col, minn=10))
    assert abs(_mean1(col, minn=2) - 0.015) < 1e-12


def test_module_documents_the_two_method_traps():
    """口径教训必须留在代码里 —— 丢了就会被下一个人（或下一个我）重新踩一遍。

    两条都是实测踩出来的：基准错配能让结论反向 0.76pp；重叠窗口能把 t 的符号翻掉。
    """
    import tools.compare_scorers as cs

    doc = cs.__doc__ or ""
    assert "流动性匹配" in doc, "丢了「基准必须流动性匹配」这条"
    assert "非重叠" in doc, "丢了「长持有期必须用非重叠子样本」这条"
    assert "walk-forward" in doc, "丢了「本工具不是 walk-forward、别挑第一名」这条"
    assert cs.NONOVERLAP == 20 and 20 in cs.HORIZONS
