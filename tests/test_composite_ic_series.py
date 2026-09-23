"""
Falsifying-style tests for data.factors.compute_composite_ic_series and suggest_weights_from_ic.

Both functions are driven with fully faked inputs (no DB):
  - compute_composite_ranking is monkeypatched on the factors module so we control the sub-scores;
  - get_connection is monkeypatched with a tiny stub whose .execute(...).df() returns a DataFrame.

The tests are designed to FAIL if the implementation is wrong (e.g. IC sign flipped, a constant
column silently treated as positive, IC_IR broadcast as a single constant, weights not summing to 1).
"""
import re

import numpy as np
import pandas as pd
import pytest

import data.factors as factors


# ─────────────────────────────────────────────────────────────────────────────
# Fake environment helpers
# ─────────────────────────────────────────────────────────────────────────────
def _build_fake_env(cr_store: dict, fwd_store: dict):
    """Return (fake_compute_composite_ranking, fake_conn) for monkeypatching."""
    def fake_compute_composite_ranking(end_date=None, weights=None):
        return cr_store[end_date]

    class FakeRel:
        def __init__(self, df):
            self._df = df

        def df(self):
            return self._df

    class FakeConn:
        def __init__(self, fwd_store, cr_store):
            self._fwd = fwd_store
            self._cr = cr_store

        def execute(self, sql, params):
            d = params[0]
            m = re.search(r"LEAD\(close,\s*(\d+)\)", sql)
            p = int(m.group(1)) if m else 1
            fwd = self._fwd[(d, p)]
            syms = self._cr[d]["symbol"].tolist()
            df = pd.DataFrame(
                {"symbol": syms, "close": 1.0, "fwd_close": 1.0 + fwd / 100.0}
            )
            return FakeRel(df)

        def close(self):
            pass

    return fake_compute_composite_ranking, FakeConn(fwd_store, cr_store)


def _make_cr(syms, scores: dict) -> pd.DataFrame:
    n = len(syms)
    df = pd.DataFrame({"symbol": syms})
    for c in ["mom_score", "vol_score", "vol_score_raw", "trend_score", "dd_score"]:
        df[c] = scores.get(c, np.full(n, 50.0))
    df["composite"] = (
        df["mom_score"] * 0.30
        + df["vol_score"] * 0.15
        + df["vol_score_raw"] * 0.20
        + df["trend_score"] * 0.20
        + df["dd_score"] * 0.15
    )
    return df


def _ic_df(records) -> pd.DataFrame:
    cols = ["因子", "列名", "IC_5d", "RankIC_5d", "IC_IR_5d", "IC_win_rate_5d", "n_dates"]
    # 保留记录中出现的额外列（如 IC_t_5d / IC_std_5d），已知列在前
    extra = []
    for r in records:
        for k in r:
            if k not in cols and k not in extra:
                extra.append(k)
    return pd.DataFrame(records, columns=cols + extra)


# ─────────────────────────────────────────────────────────────────────────────
# compute_composite_ic_series
# ─────────────────────────────────────────────────────────────────────────────
def test_ic_series_signals_classification_and_icir_not_constant(monkeypatch):
    rng = np.random.default_rng(20240901)
    dates = ["2024-01-02", "2024-04-02", "2024-07-02"]
    N = 200
    cr_store, fwd_store = {}, {}
    for d in dates:
        syms = [f"S{i:04d}" for i in range(N)]
        f = rng.normal(0, 1, N)  # base forward return
        scores = {
            "mom_score": f + rng.normal(0, 0.05, N),       # 正向, IC≈+1
            "vol_score": -f + rng.normal(0, 0.05, N),      # 反向, IC≈-1
            "vol_score_raw": np.full(N, 50.0),             # 常数 -> 样本不足
            "trend_score": f + rng.normal(0, 0.08, N),     # 正向
            "dd_score": f + rng.normal(0, 0.12, N),        # 正向
        }
        cr_store[d] = _make_cr(syms, scores)
        for p in (1, 5, 20):
            fwd_store[(d, p)] = f  # 同一前向收益用于各期

    fake_cr, fake_conn = _build_fake_env(cr_store, fwd_store)
    monkeypatch.setattr(factors, "compute_composite_ranking", fake_cr)
    monkeypatch.setattr(factors, "get_connection", lambda read_only=False: fake_conn)

    ic = factors.compute_composite_ic_series(dates, forward_periods=(5,), min_cross_section=100)

    # 6 targets, in registry order (+ composite)
    assert list(ic["因子"]) == ["momentum", "volatility", "volume", "trend", "drawdown", "composite"]
    assert ic.shape[0] == 6

    row = {r["因子"]: r for r in ic.to_dict("records")}

    # 1) 完美正相关子分 -> IC≈+1, 方向正向
    assert row["momentum"]["IC_5d"] > 0.9
    assert row["momentum"]["RankIC_5d"] > 0.9

    # 2) 完美反相关子分 -> IC≈-1, RankIC≈-1, IC_IR<0, 方向反向
    assert row["volatility"]["IC_5d"] < -0.9
    assert row["volatility"]["RankIC_5d"] < -0.9
    assert row["volatility"]["IC_IR_5d"] is not None and row["volatility"]["IC_IR_5d"] < 0

    # 3) 常数子分 -> 不能落为正向 (IC 缺失=NaN, n_dates=0)
    assert pd.isna(row["volume"]["IC_5d"])
    assert row["volume"]["n_dates"] == 0

    # 4) 回归：IC_IR 不能是对所有行广播的同一个常数
    icir = ic["IC_IR_5d"].dropna()
    assert not (icir == icir.iloc[0]).all(), "IC_IR must not be one constant broadcast across targets"
    assert row["momentum"]["IC_IR_5d"] > 0
    assert row["volatility"]["IC_IR_5d"] < 0


def test_ic_series_excludes_small_cross_section(monkeypatch):
    rng = np.random.default_rng(7)
    dates = ["2024-01-02", "2024-02-02", "2024-03-02"]
    cr_store, fwd_store = {}, {}
    for i, d in enumerate(dates):
        N = 50 if i == 0 else 200  # date 0 低于 min_cross_section
        syms = [f"D{i}S{j:04d}" for j in range(N)]
        f = rng.normal(0, 1, N)
        scores = {
            "mom_score": f, "vol_score": f, "vol_score_raw": f,
            "trend_score": f, "dd_score": f,
        }
        cr_store[d] = _make_cr(syms, scores)
        fwd_store[(d, 5)] = f

    fake_cr, fake_conn = _build_fake_env(cr_store, fwd_store)
    monkeypatch.setattr(factors, "compute_composite_ranking", fake_cr)
    monkeypatch.setattr(factors, "get_connection", lambda read_only=False: fake_conn)

    ic = factors.compute_composite_ic_series(dates, forward_periods=(5,), min_cross_section=100)
    # date 0 (50 stocks) 整日被排除 -> 恰好 2 个日期存活
    assert ic.loc[ic["因子"] == "momentum", "n_dates"].iloc[0] == 2
    # n_dates 是单列（win_period 计数），所有行一致
    assert (ic["n_dates"] == 2).all()


def test_ic_series_empty_when_no_date_survives(monkeypatch):
    cr_store = {"2024-01-02": None}  # None -> 整日跳过

    def fake_cr(end_date=None, weights=None):
        return cr_store[end_date]

    class FakeRel:
        def __init__(self, df):
            self._df = df

        def df(self):
            return self._df

    class FakeConn:
        def execute(self, sql, params):
            return FakeRel(pd.DataFrame({"symbol": [], "close": [], "fwd_close": []}))

        def close(self):
            pass

    monkeypatch.setattr(factors, "compute_composite_ranking", fake_cr)
    monkeypatch.setattr(factors, "get_connection", lambda read_only=False: FakeConn())

    ic = factors.compute_composite_ic_series(["2024-01-02"], forward_periods=(5,), min_cross_section=100)
    assert ic.empty


def test_ic_series_additive_significance_columns(monkeypatch):
    # 3 个 as_of 日期，momentum 完美正相关（带微噪声使 std>0）
    rng = np.random.default_rng(99)
    dates = ["2024-01-02", "2024-04-02", "2024-07-02"]
    N = 200
    cr_store, fwd_store = {}, {}
    for d in dates:
        syms = [f"S{i:04d}" for i in range(N)]
        f = rng.normal(0, 1, N)
        cr_store[d] = _make_cr(syms, {
            "mom_score": f + rng.normal(0, 0.05, N),
            "vol_score": -f + rng.normal(0, 0.05, N),
            "vol_score_raw": np.full(N, 50.0),
            "trend_score": f + rng.normal(0, 0.08, N),
            "dd_score": f + rng.normal(0, 0.12, N),
        })
        for p in (1, 5, 20):
            fwd_store[(d, p)] = f
    fake_cr, fake_conn = _build_fake_env(cr_store, fwd_store)
    monkeypatch.setattr(factors, "compute_composite_ranking", fake_cr)
    monkeypatch.setattr(factors, "get_connection", lambda read_only=False: fake_conn)

    ic = factors.compute_composite_ic_series(dates, forward_periods=(5,), min_cross_section=100)
    # 既有列保持
    for c in ["因子", "列名", "IC_5d", "RankIC_5d", "IC_IR_5d", "IC_win_rate_5d", "n_dates"]:
        assert c in ic.columns
    # 新增显著性附加列存在
    for c in ["IC_std_5d", "IC_median_5d", "IC_t_5d", "n_dates_5d"]:
        assert c in ic.columns
    # 关系：IC_t = IC_IR * sqrt(n)（std>0 时）
    mom = ic.loc[ic["因子"] == "momentum"].iloc[0]
    n = mom["n_dates_5d"]
    assert n == 3
    assert n == mom["n_dates"]  # 单列与逐期一致（本场景各期同 n）
    assert abs(mom["IC_t_5d"] - mom["IC_IR_5d"] * np.sqrt(n)) < 1e-3
    # 常数子分（被跳过）：IC_std / IC_t 应为缺失
    vol = ic.loc[ic["因子"] == "volume"].iloc[0]
    assert pd.isna(vol["IC_std_5d"])
    assert pd.isna(vol["IC_t_5d"])


# ─────────────────────────────────────────────────────────────────────────────
# suggest_weights_from_ic
# ─────────────────────────────────────────────────────────────────────────────
def test_suggest_mixed_signs_only_on_positives_sums_to_one(monkeypatch):
    ic = _ic_df([
        {"因子": "momentum", "列名": "mom_score", "IC_5d": 0.10, "RankIC_5d": 0.10, "IC_IR_5d": 2.0, "IC_win_rate_5d": 0.70, "n_dates": 10},
        {"因子": "volatility", "列名": "vol_score", "IC_IR_5d": -1.0, "n_dates": 10},
        {"因子": "volume", "列名": "vol_score_raw", "IC_IR_5d": 0.5, "n_dates": 10},
        {"因子": "trend", "列名": "trend_score", "IC_IR_5d": 1.0, "n_dates": 10},
        {"因子": "drawdown", "列名": "dd_score", "IC_IR_5d": 1.5, "n_dates": 10},
        {"因子": "composite", "列名": "composite", "IC_IR_5d": 1.2, "n_dates": 10},
    ])
    w = factors.suggest_weights_from_ic(ic, period=5, metric="IC_IR", cap=0.5, min_dates=3)

    # 反向(显著) 行（IC_IR 为负且 |t|>=2）建议权重为 0
    assert w.loc[w["子分"] == "volatility", "建议权重"].iloc[0] == 0.0
    assert w.loc[w["子分"] == "volatility", "方向"].iloc[0] == "反向(显著)"
    # 正向行（含 显著/不显著）建议权重归一化和 = 1.0 (+/-1e-9)
    pos = w[w["方向"].str.startswith("正向")]
    assert abs(pos["建议权重"].sum() - 1.0) < 1e-9
    # 当前权重来自 COMPOSITE_DEFAULT_WEIGHTS
    assert w.loc[w["子分"] == "momentum", "当前权重"].iloc[0] == 0.30
    # 等权参考 = 1/5
    assert set(w["等权参考"]) == {0.2}
    assert {"差值(建议-当前)", "稳健建议权重", "显著性", "t统计量", "差值(稳健-当前)"} <= set(w.columns)
    # 稳健建议权重也归一化到 1.0
    assert abs(w["稳健建议权重"].sum() - 1.0) < 1e-9
    # 有显著正信号时，显著行稳健权重应高于其当前权重
    assert w.loc[w["子分"] == "momentum", "稳健建议权重"].iloc[0] > w.loc[w["子分"] == "momentum", "当前权重"].iloc[0]


def test_suggest_all_negative_all_zero(monkeypatch):
    # 全部为负且 |t|<2（无显著证据）：naive 建议权重全 0；稳健权重维持现状(=当前权重)
    ic = _ic_df([
        {"因子": "momentum", "列名": "mom_score", "IC_IR_5d": -0.30, "n_dates": 10},
        {"因子": "volatility", "列名": "vol_score", "IC_IR_5d": -0.30, "n_dates": 10},
        {"因子": "volume", "列名": "vol_score_raw", "IC_IR_5d": -0.30, "n_dates": 10},
        {"因子": "trend", "列名": "trend_score", "IC_IR_5d": -0.30, "n_dates": 10},
        {"因子": "drawdown", "列名": "dd_score", "IC_IR_5d": -0.30, "n_dates": 10},
    ])
    w = factors.suggest_weights_from_ic(ic, period=5)
    assert (w["建议权重"] == 0.0).all()  # 全部为负 -> naive 权重 0
    assert w["方向"].str.startswith("反向").all()
    # 无显著证据 -> 稳健权重维持现状（=归一化当前权重）
    assert (w["稳健建议权重"] - w["当前权重"]).abs().max() < 1e-9
    assert w["说明"].str.contains("证据不足").all()


def test_suggest_insufficient_dates(monkeypatch):
    ic = _ic_df([
        {"因子": "momentum", "列名": "mom_score", "IC_IR_5d": 2.0, "n_dates": 1},
        {"因子": "volatility", "列名": "vol_score", "IC_IR_5d": -1.0, "n_dates": 1},
        {"因子": "volume", "列名": "vol_score_raw", "IC_IR_5d": 0.5, "n_dates": 1},
        {"因子": "trend", "列名": "trend_score", "IC_IR_5d": 1.0, "n_dates": 1},
        {"因子": "drawdown", "列名": "dd_score", "IC_IR_5d": 1.5, "n_dates": 1},
    ])
    w = factors.suggest_weights_from_ic(ic, period=5, min_dates=3)
    assert (w["方向"] == "样本不足").all()
    assert (w["建议权重"] == 0.0).all()
    # 样本不足 -> 无任何显著证据 -> 稳健建议权重 = 归一化当前权重（维持现状）
    assert (w["稳健建议权重"] - w["当前权重"]).abs().max() < 1e-9
    assert w["说明"].str.contains("证据不足").all()


def test_suggest_cap_binds(monkeypatch):
    ic = _ic_df([
        {"因子": "momentum", "列名": "mom_score", "IC_IR_5d": 10.0, "n_dates": 10},
        {"因子": "volatility", "列名": "vol_score", "IC_IR_5d": 1.0, "n_dates": 10},
        {"因子": "volume", "列名": "vol_score_raw", "IC_IR_5d": 1.0, "n_dates": 10},
        {"因子": "trend", "列名": "trend_score", "IC_IR_5d": 1.0, "n_dates": 10},
        {"因子": "drawdown", "列名": "dd_score", "IC_IR_5d": 1.0, "n_dates": 10},
    ])
    w = factors.suggest_weights_from_ic(ic, period=5, metric="IC_IR", cap=0.5)
    dom = w.loc[w["子分"] == "momentum"].iloc[0]
    # 主导行被 clip 到 0.5 后再 renormalize -> 仍 > 0.5，且说明须提到 cap
    assert dom["建议权重"] > 0.5
    assert ("cap" in dom["说明"].lower()) or ("截断" in dom["说明"])
    # 其余行 <= cap
    others = w[w["子分"] != "momentum"]["建议权重"]
    assert (others <= 0.5 + 1e-9).all()
    # 稳健建议权重同样归一化到 1.0
    assert abs(w["稳健建议权重"].sum() - 1.0) < 1e-9


def test_suggest_no_significance_keeps_current_weights(monkeypatch):
    # 用团队 lead 的真值复刻：7 期，所有 |t| < 2，无任何显著证据
    ic = _ic_df([
        {"因子": "momentum",   "列名": "mom_score",     "IC_IR_5d": -0.3130, "IC_t_5d": -0.83, "n_dates": 7},
        {"因子": "volatility", "列名": "vol_score",     "IC_IR_5d":  0.4015, "IC_t_5d":  1.06, "n_dates": 7},
        {"因子": "volume",     "列名": "vol_score_raw", "IC_IR_5d":  0.2318, "IC_t_5d":  0.61, "n_dates": 7},
        {"因子": "trend",      "列名": "trend_score",   "IC_IR_5d": -0.2718, "IC_t_5d": -0.72, "n_dates": 7},
        {"因子": "drawdown",   "列名": "dd_score",      "IC_IR_5d": -0.2127, "IC_t_5d": -0.56, "n_dates": 7},
    ])
    w = factors.suggest_weights_from_ic(ic, period=5, min_dates=3)
    # 无任何显著 -> 全部 不显著（也不含 样本不足）
    assert (w["方向"].str.contains("不显著")).all()
    # 稳健建议权重 = 归一化当前权重（即维持现状，不凭噪声重定权）
    for _, r in w.iterrows():
        assert abs(r["稳健建议权重"] - r["当前权重"]) < 1e-9
    assert abs(w["稳健建议权重"].sum() - 1.0) < 1e-9
    # 说明：证据不足 + 小样本(<20)警示
    assert w["说明"].str.contains("证据不足").all()
    assert w["说明"].str.contains("期样本").all()
    # 建议权重（naive）仍算出，但与稳健不同（不应据此行动）
    assert (w["建议权重"] != w["稳健建议权重"]).any()


def test_suggest_one_significant_positive(monkeypatch):
    # 仅 momentum 显著为正（大正均值 + 小但非零 std -> IC_IR*sqrt(n)>=2）
    ic = _ic_df([
        {"因子": "momentum",   "列名": "mom_score",     "IC_IR_5d": 0.30, "IC_t_5d": 2.5, "n_dates": 7},
        {"因子": "volatility", "列名": "vol_score",     "IC_IR_5d": 0.10, "IC_t_5d": 0.5, "n_dates": 7},
        {"因子": "volume",     "列名": "vol_score_raw", "IC_IR_5d": 0.05, "IC_t_5d": 0.3, "n_dates": 7},
        {"因子": "trend",      "列名": "trend_score",   "IC_IR_5d": 0.08, "IC_t_5d": 0.4, "n_dates": 7},
        {"因子": "drawdown",   "列名": "dd_score",      "IC_IR_5d": 0.06, "IC_t_5d": 0.3, "n_dates": 7},
    ])
    w = factors.suggest_weights_from_ic(ic, period=5, min_dates=3)
    mom = w.loc[w["子分"] == "momentum"].iloc[0]
    assert mom["方向"] == "正向(显著)"
    assert mom["显著性"] == "显著(|t|>=2)"
    # 有显著正信号 -> 稳健权重与现状不同，且显著行被放大（>当前权重），其余仍保留正权重
    assert mom["稳健建议权重"] > mom["当前权重"]
    assert (w["稳健建议权重"] > 0).all()
    assert abs(w["稳健建议权重"].sum() - 1.0) < 1e-9


def test_suggest_one_significant_negative(monkeypatch):
    # 仅 drawdown 显著为负 -> 反向(显著)，稳健权重应为 0
    ic = _ic_df([
        {"因子": "momentum",   "列名": "mom_score",     "IC_IR_5d": 0.10, "IC_t_5d": 0.5, "n_dates": 7},
        {"因子": "volatility", "列名": "vol_score",     "IC_IR_5d": 0.10, "IC_t_5d": 0.5, "n_dates": 7},
        {"因子": "volume",     "列名": "vol_score_raw", "IC_IR_5d": 0.05, "IC_t_5d": 0.3, "n_dates": 7},
        {"因子": "trend",      "列名": "trend_score",   "IC_IR_5d": 0.08, "IC_t_5d": 0.4, "n_dates": 7},
        {"因子": "drawdown",   "列名": "dd_score",      "IC_IR_5d": -0.30, "IC_t_5d": -2.5, "n_dates": 7},
    ])
    w = factors.suggest_weights_from_ic(ic, period=5, min_dates=3)
    dd = w.loc[w["子分"] == "drawdown"].iloc[0]
    assert dd["方向"] == "反向(显著)"
    assert dd["稳健建议权重"] == 0.0
    assert abs(w["稳健建议权重"].sum() - 1.0) < 1e-9


def test_suggest_t_unavailable_not_significant(monkeypatch):
    # 缺失 IC_t 列 -> 退化用 IC_IR*sqrt(n) 推导；此处 |t|<2 -> 不得判为显著
    ic = _ic_df([
        {"因子": "momentum",   "列名": "mom_score",     "IC_IR_5d": 0.20, "n_dates": 7},
        {"因子": "volatility", "列名": "vol_score",     "IC_IR_5d": 0.15, "n_dates": 7},
        {"因子": "volume",     "列名": "vol_score_raw", "IC_IR_5d": 0.10, "n_dates": 7},
        {"因子": "trend",      "列名": "trend_score",   "IC_IR_5d": 0.18, "n_dates": 7},
        {"因子": "drawdown",   "列名": "dd_score",      "IC_IR_5d": -0.20, "n_dates": 7},
    ])
    assert "IC_t_5d" not in ic.columns
    w = factors.suggest_weights_from_ic(ic, period=5, min_dates=3)
    # 注意：'不显著' 也含 '显著' 子串，必须用 '(显著)' 精确匹配
    assert not w["方向"].str.contains(r"\(显著\)").any()
    # 仍由 IC_IR 推导出 t（t统计量 非 NaN）
    assert w["t统计量"].notna().all()


def test_suggest_min_signif_t_used(monkeypatch):
    # 同 n=7 (sqrt≈2.6458)：IC_IR 刚好跨过 |t|=2 阈值
    #  momentum: IC_IR=0.74 -> t≈1.96 < 2 -> 不显著
    #  volatility: IC_IR=0.76 -> t≈2.01 >= 2 -> 显著
    ic = _ic_df([
        {"因子": "momentum",   "列名": "mom_score",     "IC_IR_5d": 0.74, "n_dates": 7},
        {"因子": "volatility", "列名": "vol_score",     "IC_IR_5d": 0.76, "n_dates": 7},
        {"因子": "volume",     "列名": "vol_score_raw", "IC_IR_5d": 0.74, "n_dates": 7},
        {"因子": "trend",      "列名": "trend_score",   "IC_IR_5d": 0.74, "n_dates": 7},
        {"因子": "drawdown",   "列名": "dd_score",      "IC_IR_5d": 0.74, "n_dates": 7},
    ])
    w = factors.suggest_weights_from_ic(ic, period=5, min_dates=3)
    mom = w.loc[w["子分"] == "momentum"].iloc[0]
    vol = w.loc[w["子分"] == "volatility"].iloc[0]
    assert "(显著)" not in mom["方向"]   # t≈1.96<2 -> 不显著
    assert "(显著)" in vol["方向"]       # t≈2.01>=2 -> 显著


def test_suggest_small_sample_caveat(monkeypatch):
    # n_dates < 20 -> 说明 含小样本警示
    ic = _ic_df([
        {"因子": "momentum",   "列名": "mom_score",     "IC_IR_5d": 0.10, "IC_t_5d": 0.5, "n_dates": 7},
        {"因子": "volatility", "列名": "vol_score",     "IC_IR_5d": 0.10, "IC_t_5d": 0.5, "n_dates": 7},
        {"因子": "volume",     "列名": "vol_score_raw", "IC_IR_5d": 0.05, "IC_t_5d": 0.3, "n_dates": 7},
        {"因子": "trend",      "列名": "trend_score",   "IC_IR_5d": 0.08, "IC_t_5d": 0.4, "n_dates": 7},
        {"因子": "drawdown",   "列名": "dd_score",      "IC_IR_5d": 0.06, "IC_t_5d": 0.3, "n_dates": 7},
    ])
    w = factors.suggest_weights_from_ic(ic, period=5, min_dates=3)
    assert w["说明"].str.contains("期样本").all()
    assert w["说明"].str.contains("IC 不显著").all()
    # 对照：n_dates >= 20 时不带该警示
    ic2 = _ic_df([
        {"因子": "momentum",   "列名": "mom_score",     "IC_IR_5d": 0.10, "IC_t_5d": 0.5, "n_dates": 30},
        {"因子": "volatility", "列名": "vol_score",     "IC_IR_5d": 0.10, "IC_t_5d": 0.5, "n_dates": 30},
        {"因子": "volume",     "列名": "vol_score_raw", "IC_IR_5d": 0.05, "IC_t_5d": 0.3, "n_dates": 30},
        {"因子": "trend",      "列名": "trend_score",   "IC_IR_5d": 0.08, "IC_t_5d": 0.4, "n_dates": 30},
        {"因子": "drawdown",   "列名": "dd_score",      "IC_IR_5d": 0.06, "IC_t_5d": 0.3, "n_dates": 30},
    ])
    w2 = factors.suggest_weights_from_ic(ic2, period=5, min_dates=3)
    assert not w2["说明"].str.contains("期样本").any()


def test_suggest_missing_metric_raises(monkeypatch):
    ic = _ic_df([
        {"因子": "momentum", "列名": "mom_score", "IC_IR_5d": 1.0, "n_dates": 10},
        {"因子": "volatility", "列名": "vol_score", "IC_IR_5d": 1.0, "n_dates": 10},
        {"因子": "volume", "列名": "vol_score_raw", "IC_IR_5d": 1.0, "n_dates": 10},
        {"因子": "trend", "列名": "trend_score", "IC_IR_5d": 1.0, "n_dates": 10},
        {"因子": "drawdown", "列名": "dd_score", "IC_IR_5d": 1.0, "n_dates": 10},
    ])
    with pytest.raises(ValueError):
        factors.suggest_weights_from_ic(ic, period=99, metric="IC_IR")


# ─────────────────────────────────────────────────────────────────────────────
# Backward-compat: compute_composite_ranking(weights=None) == documented defaults
# ─────────────────────────────────────────────────────────────────────────────
def test_composite_ranking_default_weights_backward_compat(monkeypatch):
    def fake_cached_factor(name, end_date, fn):
        n = 10
        syms = [f"X{i:03d}" for i in range(n)]
        base = pd.DataFrame({"symbol": syms})
        if name == "momentum":
            for c in ["mom_5d", "mom_10d", "mom_20d", "mom_60d"]:
                base[c] = np.arange(n)
        elif name == "volatility":
            base["vol_rank_score"] = np.arange(n)
        elif name == "volume":
            base["vol5_ratio"] = np.arange(n)
            base["volume_rank_score"] = np.arange(n)
        elif name == "trend":
            base["ma20_dist"] = np.arange(n)
            base["ma60_dist"] = np.arange(n)
            base["trend_score"] = np.arange(n)
        elif name == "drawdown":
            base["max_dd_60d"] = np.arange(n)
            base["dd_rank_score"] = np.arange(n)
        return base

    monkeypatch.setattr(factors, "_cached_factor", fake_cached_factor)

    cr_none = factors.compute_composite_ranking(end_date="2024-01-01", weights=None)
    cr_def = factors.compute_composite_ranking(
        end_date="2024-01-01", weights=dict(factors.COMPOSITE_DEFAULT_WEIGHTS)
    )
    pd.testing.assert_series_equal(cr_none["composite"], cr_def["composite"])
    assert abs(sum(factors.COMPOSITE_DEFAULT_WEIGHTS.values()) - 1.0) < 1e-9
