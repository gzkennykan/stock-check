"""M25-A：组合回测 universe 的「当日截面剔除高量比」守卫。

被测对象：``tools/portfolio_backtest.compute_vr_exclusion`` 与
``run_portfolio(..., exclude=...)``。

口径要点（改动前必读）
----------------------
* 量比 ``vr = volume / rolling_mean(volume, 20)``，滚动窗口**含当日**、不 shift：
  当日成交量收盘后即可知，调仓在**次日开盘**，合法且无前视。
* 截面判定：同一天所有有 vr 的股票一起取 ``1-frac`` 分位，``vr > 分位`` → 当日剔除。
* 当日有效样本数 ``< min_xs`` → 当日不判定（全 False），避免小样本误杀。
* ``frac<=0`` → 全 False（默认行为与改造前逐位一致）。

⚠️ 合成 panel 必须给够 20 天历史：``rolling(20)`` 前 19 天是 NaN，所以「3 个
判定日」的 panel 实际是 23 天 × 30 只，断言只落在后 3 天。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from tools.portfolio_backtest import compute_vr_exclusion, run_portfolio

N_SYM = 30
N_HIST = 20                      # rolling(20) 需要的历史天数
N_TEST = 3                       # 判定日
N_DAYS = N_HIST + N_TEST
FRAC = 0.20
MIN_XS = 5


def _dates(n: int = N_DAYS) -> np.ndarray:
    return pd.bdate_range("2024-01-02", periods=n).to_numpy("datetime64[ns]")


def _base_volumes() -> np.ndarray:
    """(30, 23) 成交量：前 20 天全是 1e6；后 3 天按股票单调放大 5%。

    这样第 20/21/22 天的滚动均值 = ``(k*1e6 + m*v_i)/20``，
    而 ``f(v) = 20v/(k*1e6 + m*v)`` 在 v>0 上**严格单调递增**
    ⇒ 按 vr 排序 == 按当日 volume 排序，断言可以写成「剔除量最大的 6 只」。
    """
    v = np.full((N_SYM, N_DAYS), 1e6)
    ladder = 1.0 + 0.05 * np.arange(N_SYM)
    v[:, N_HIST:] = ladder[:, None] * 1e6
    return v


def _panel(volumes: np.ndarray, dates: np.ndarray) -> dict:
    panel = {}
    for i in range(volumes.shape[0]):
        panel[f"{i:03d}"] = {"dates": dates.copy(),
                             "volume": volumes[i].astype(float)}
    return panel


def _flag_counts(exclude: dict, day: int) -> set[str]:
    return {s for s, m in exclude.items() if m[day]}


# ────────────────────────── 1. 构造正确 ──────────────────────────

def test_excludes_top_frac_each_day_and_hits_highest_vr():
    vol = _base_volumes()
    dates = _dates()
    panel = _panel(vol, dates)
    ex = compute_vr_exclusion(panel, dates, frac=FRAC, min_xs=MIN_XS)

    # 逐行对齐
    for s in panel:
        assert len(ex[s]) == len(panel[s]["dates"])
        assert ex[s].dtype == bool

    # 第 0~18 天 vr 为 NaN；第 19 天窗口刚满、全池 vr 相同（1.0，无剔除）
    assert not any(m[:N_HIST].any() for m in ex.values())

    top = {f"{i:03d}" for i in range(N_SYM - 6, N_SYM)}   # 量最大的 6 只
    for day in range(N_HIST, N_DAYS):
        hit = _flag_counts(ex, day)
        assert len(hit) == 6, f"第 {day} 天剔除数应恰为 20%×30=6，实际 {len(hit)}"
        assert hit == top, f"第 {day} 天剔除的应是最高的 6 只量"


# ────────────────────────── 2. 无前视 ──────────────────────────

def test_no_lookahead_last_day_spike_only_affects_last_day():
    vol = _base_volumes()
    spiked = vol.copy()
    spiked[7, -1] = 1e12                       # 只把「最后一天」的 007 号改成巨量
    dates = _dates()

    base = compute_vr_exclusion(_panel(vol, dates), dates, frac=FRAC, min_xs=MIN_XS)
    mod = compute_vr_exclusion(_panel(spiked, dates), dates, frac=FRAC, min_xs=MIN_XS)

    for s in base:
        assert np.array_equal(base[s][:-1], mod[s][:-1]), \
            f"{s} 的历史判定被未来成交量改动了（前视）"
    assert not base["007"][-1]
    assert mod["007"][-1], "最后一天的巨量股没有被剔除"


# ────────────────────────── 3. 小样本不误杀 ──────────────────────────

def test_small_cross_section_day_not_filtered():
    vol = _base_volumes()
    dates = _dates()
    panel = _panel(vol, dates)

    ex = compute_vr_exclusion(panel, dates, frac=FRAC, min_xs=500)   # 只有 30 只
    assert not any(m.any() for m in ex.values())

    # 对照组：同一个 panel 把门槛降到 5 → 必须真的剔（证明上面不是因为没算出来）
    ex2 = compute_vr_exclusion(panel, dates, frac=FRAC, min_xs=MIN_XS)
    assert ex2["029"][-1]


# ────────────────────────── 4. 关闭开关 = 默认行为 ──────────────────────────

def test_frac_zero_is_all_false():
    vol = _base_volumes()
    dates = _dates()
    panel = _panel(vol, dates)
    for frac in (0.0, 0):
        ex = compute_vr_exclusion(panel, dates, frac=frac, min_xs=MIN_XS)
        assert not any(m.any() for m in ex.values())


# ────────────────────────── 5. run_portfolio 接线 ──────────────────────────

def _trading_panel(n_days: int = 6) -> tuple[dict, np.ndarray]:
    dts = pd.bdate_range("2024-01-02", periods=n_days).to_numpy("datetime64[ns]")
    panel = {}
    for s, px in (("AAA", 10.0), ("BBB", 20.0)):
        panel[s] = {
            "dates": dts.copy(), "pos": {d: i for i, d in enumerate(dts)},
            "open": np.full(n_days, px), "high": np.full(n_days, px),
            "low": np.full(n_days, px), "close": np.full(n_days, px),
            "score": np.ones(n_days), "sig": np.ones(n_days, dtype=bool),
        }
    return panel, dts


def _run(panel, dts, exclude=None):
    return run_portfolio(panel, dts, top_n=1, slots=1, init_cash=1_000_000.0,
                         max_hold=2, stop_loss=None, take_profit=None,
                         slippage=0.0, randomize=False, seed=0,
                         split_date=None, market_ok=None, exclude=exclude)


def test_run_portfolio_skips_excluded_candidates():
    panel, dts = _trading_panel()
    off = {s: np.zeros(len(dts), dtype=bool) for s in panel}
    assert len(_run(panel, dts, off)["trades"]) == 1     # 不剔除：确实会开仓

    on = {s: np.ones(len(dts), dtype=bool) for s in panel}
    assert len(_run(panel, dts, on)["trades"]) == 0      # 全剔除：一笔都开不出来


def test_exclusion_does_not_force_exit_of_existing_position():
    panel, dts = _trading_panel()
    # 只在开仓（第 1 天）之后才剔除 → 已有持仓必须照常走到 max_hold 出场
    late = {s: np.array([False, False] + [True] * (len(dts) - 2))
            for s in panel}
    res = _run(panel, dts, late)
    assert len(res["trades"]) == 1
    tr = res["trades"].iloc[0]
    assert tr["symbol"] == "AAA"
    assert tr["reason"] == "time"
    assert pd.Timestamp(tr["sell_date"]) == pd.Timestamp(dts[4])   # max_hold=2 → 第 5 天到期
