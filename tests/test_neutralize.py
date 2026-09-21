"""行业 + 市值中性化（data/neutralize.py）回归测试。

覆盖：
  (a) **证伪型**：人为造出「分数 = 行业效应 + 市值效应 + 噪声」的合成数据，
      中性化后行业 R² 与「分数 vs log 市值」的相关系数都必须塌到 0 附近。
      这条同时是护栏的自我证伪 —— 若 neutralize_score 退化成空操作，它必然失败。
  (b) 降级：缺 industry / 缺 market_cap / 两者都缺 / 样本过少 → 不抛异常、如实标注 dropped。
  (c) 两者都不可用时退化为百分位排名，且与原分**单调一致**（Spearman = 1.0，信息无损）。
  (d) 原分含 NaN 的行 → 中性分填 50（中性），不填 0（0 会把它打成最差，属隐性偏差），
      且这些行被排除出回归。
  (e) 真实快照（存在才跑）：顺势分/埋伏分对市值相关与行业 R² 都必须显著下降。

不联网；真实快照测试在快照缺失时 skip（不伪造数据）。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import numpy as np
import pandas as pd
import pytest

from data.neutralize import neutralize_score, neutralize_series


def _synthetic(n: int = 2000, seed: int = 0):
    """造出「分数 = 行业效应 + 市值效应 + 噪声」的横截面。"""
    rng = np.random.default_rng(seed)
    ind = rng.choice(["甲", "乙", "丙", "丁", "戊"], size=n)
    ind_effect = pd.Series(ind).map({"甲": 10.0, "乙": -5.0, "丙": 0.0,
                                     "丁": 20.0, "戊": -15.0}).to_numpy()
    mc = 10 ** rng.uniform(4, 8, size=n)
    size_effect = (np.log10(mc) - 6.0) * 8.0
    noise = rng.normal(0, 3, size=n)
    score = 50.0 + ind_effect + size_effect + noise
    df = pd.DataFrame({"industry": ind, "market_cap": mc})
    return df, pd.Series(score, index=df.index)


def _r2_industry(y: pd.Series, ind: pd.Series) -> float:
    """y 对行业哑变量回归的 R²（独立用 numpy lstsq 复算，不调被测代码）。"""
    d = pd.get_dummies(ind, drop_first=True, dtype=float)
    X = np.column_stack([np.ones(len(d)), d.to_numpy()])
    yv = np.asarray(y, dtype=float)
    beta, *_ = np.linalg.lstsq(X, yv, rcond=None)
    pred = X @ beta
    return float(1 - ((yv - pred) ** 2).sum() / ((yv - yv.mean()) ** 2).sum())


def _corr_log_size(y: pd.Series, mc: pd.Series) -> float:
    lg = np.log10(pd.to_numeric(mc, errors="coerce"))
    return float(pd.Series(np.asarray(y, dtype=float)).corr(pd.Series(lg.to_numpy())))


# ── (a) 证伪型：合成暴露必须被消掉 ──────────────────────────────────
def test_removes_synthetic_industry_and_size_exposure():
    df, s = _synthetic()
    r2_before = _r2_industry(s, df["industry"])
    corr_before = _corr_log_size(s, df["market_cap"])
    assert r2_before > 0.3, f"合成数据的行业暴露过低（{r2_before:.3f}），测试失去意义"
    assert abs(corr_before) > 0.3, f"合成数据的市值暴露过低（{corr_before:.3f}），测试失去意义"

    res = neutralize_score(s, df)

    r2_after = _r2_industry(res.score, df["industry"])
    corr_after = _corr_log_size(res.score, df["market_cap"])
    assert r2_after < 0.01, f"行业暴露未消除：R² {r2_before:.3f} → {r2_after:.3f}"
    assert abs(corr_after) < 0.05, f"市值暴露未消除：corr {corr_before:+.3f} → {corr_after:+.3f}"
    assert res.used_industry and res.used_size
    assert res.n_industry_groups == 5
    assert res.n_fitted == len(df)


def test_partial_terms_are_explicit():
    """只开行业 / 只开市值时，元信息必须如实反映，不能假装两个都做了。"""
    df, s = _synthetic()
    only_ind = neutralize_score(s, df, by_size=False)
    assert only_ind.used_industry and not only_ind.used_size
    assert "行业" in only_ind.describe() and "未启用" in only_ind.describe()

    only_size = neutralize_score(s, df, by_industry=False)
    assert only_size.used_size and not only_size.used_industry


# ── (b) 降级路径 ───────────────────────────────────────────────────
def test_degrade_missing_industry_column():
    df, s = _synthetic()
    res = neutralize_score(s, df.drop(columns=["industry"]))
    assert not res.used_industry and res.used_size
    assert any("industry" in d for d in res.dropped), res.dropped
    assert res.score.notna().all()


def test_degrade_missing_market_cap_column():
    df, s = _synthetic()
    res = neutralize_score(s, df.drop(columns=["market_cap"]))
    assert res.used_industry and not res.used_size
    assert any("market_cap" in d for d in res.dropped), res.dropped


def test_degrade_single_industry_group():
    """行业只有一个取值 → 行业项无效，必须降级而不是造出一列常量哑变量。"""
    df, s = _synthetic(n=200)
    df["industry"] = "唯一"
    res = neutralize_score(s, df)
    assert not res.used_industry
    assert res.used_size


def test_small_sample_does_not_crash():
    df, s = _synthetic(n=3)
    res = neutralize_score(s, df)
    assert res.score.notna().all()
    assert res.dropped, "样本过少时应如实说明降级原因"
    assert len(res.score) == 3


# ── (c) 无中性化维度时退化为单调无损的百分位排名 ────────────────────
def test_both_terms_unavailable_is_monotone_noop():
    df, s = _synthetic()
    res = neutralize_score(s, df.drop(columns=["industry", "market_cap"]))
    assert not res.used_industry and not res.used_size
    # 降级原因要具体（比一句「无可用的中性化维度」更有用于排查）
    assert any("industry" in d for d in res.dropped), res.dropped
    assert any("market_cap" in d for d in res.dropped), res.dropped
    # 百分位排名是单调变换 → Spearman 必须精确为 1（信息无损，没做伪中性化）
    rho = pd.Series(np.asarray(res.score, dtype=float)).corr(
        pd.Series(np.asarray(s, dtype=float)), method="spearman")
    assert abs(rho - 1.0) < 1e-9, f"退化路径与原分不单调一致：Spearman={rho}"


# ── (d) NaN 处理 ───────────────────────────────────────────────────
def test_nan_score_becomes_neutral_not_zero():
    df, s = _synthetic(n=500)
    s_nan = s.copy()
    s_nan.iloc[:7] = np.nan
    res = neutralize_score(s_nan, df)
    assert (res.score.iloc[:7] == 50.0).all(), "NaN 行应填中性 50，而不是 0（隐性偏差）"
    assert res.n_fitted == len(df) - 7, "NaN 行必须被排除出回归"
    assert res.n_rows == len(df)
    assert res.score.notna().all()


# ── (e) 真实快照：两个评分对市值/行业的暴露都必须显著下降 ───────────
def test_real_snapshot_exposure_drops():
    cache = os.path.join(_ROOT, "data_cache", "_combined_cache.csv")
    if not os.path.exists(cache):
        pytest.skip(f"缺少离线快照 {cache}，跳过（不伪造数据）")
    from data.factors import compute_trend_score, compute_ambush_score

    df = pd.read_csv(cache)
    if "name" in df.columns:
        df = df[~df["name"].astype(str).str.contains("ST|退")]

    checked = 0
    for fn, tag in ((compute_trend_score, "顺势分"), (compute_ambush_score, "埋伏分")):
        raw = fn(df, neutralize=False)
        res = neutralize_score(raw, df)
        assert res.used_industry and res.used_size, f"{tag} 中性化未生效: {res.describe()}"

        r2_b, r2_a = _r2_industry(raw, df["industry"]), _r2_industry(res.score, df["industry"])
        c_b, c_a = _corr_log_size(raw, df["market_cap"]), _corr_log_size(res.score, df["market_cap"])
        assert r2_a < r2_b * 0.1, f"{tag} 行业暴露下降不足：R² {r2_b:.4f} → {r2_a:.4f}"
        assert abs(c_a) < abs(c_b), f"{tag} 市值暴露未下降：corr {c_b:+.4f} → {c_a:+.4f}"
        assert abs(c_a) < 0.05, f"{tag} 中性化后仍有市值暴露：corr {c_a:+.4f}"
        checked += 1
    assert checked == 2


def test_neutralize_series_wrapper_matches():
    df, s = _synthetic(n=300)
    a = neutralize_series(s, df)
    b = neutralize_score(s, df).score
    assert a.equals(b)
