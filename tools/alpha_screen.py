# -*- coding: utf-8 -*-
"""
Alpha 筛选器：把"猜策略"变成"系统性搜索 + 强制置换检验"。

为什么需要它
------------
两轮实测已经证明，**样本内/外切分根本挡不住 β 陷阱**：
  - 分钟版：样本外 54 组全负（那是熊市，β 为负）
  - 日线版：样本外 106/108 组为正、最佳 +2.447%（那是牛市，β 为正）
    但置换检验显示：随机信号 +0.7998%，真实策略 +0.7292%，z = −1.17，百分位 0/8
    → 那个 +2.447% 全是 β，选股条件本身是**负 alpha**

结论：**唯一可信的判据是置换检验**，不是样本外收益。
本脚本对一批候选信号逐个跑「真实 1 次 + 随机 N 次」，输出 z 分数排行。

⚠️ 口径：本脚本的 z 是 **stock_timing**（打乱该股自己的信号日期，测个股择时）——
   因此「z > 3 才算真信号、|z| < 2 基本等同于随机」这个阈值**只在本口径下解读**；
   决策结论以 **universe** 口径为准（见 analysis/significance.py）。

信号库（每个都是"猜"，但判据是硬的）
------------------------------------
  momentum_up       追涨：涨幅[4%,7%] + 放量1.5×      ← 已被证伪，作参照
  reversal_down     反转：跌幅[-7%,-2%] + 放量1.5×
  breakout_60       突破：收盘创 60 日新高
  breakout_20       突破：收盘创 20 日新高
  ma_bull           趋势：MA5 > MA20 > MA60 多头排列
  pullback_uptrend  回调：MA20 上行 + 当日小跌 + 缩量
  shrink_after_up   缩量整理：前日大涨，当日缩量小跌
  low_vol_break     低波动突破

用法:
    python tools/alpha_screen.py --limit 1200 --random 5
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import duckdb  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from analysis.significance import decision_banner, format_z_line  # noqa: E402
from backtest.daily_data import load_book, load_names  # noqa: E402
from backtest.daily_engine import DailyConfig, backtest_daily, summarize  # noqa: E402

DAILY_DB = ROOT / "data_cache" / "stock_system.duckdb"


# ─────────────────────────────────────────────────────────────
# 信号库：函数签名 (df) -> bool ndarray
# df 含 trade_date / open / high / low / close / volume（前复权价）
# ─────────────────────────────────────────────────────────────
def _f(d: pd.DataFrame) -> pd.DataFrame:
    close = d["close"].astype(float)
    out = pd.DataFrame(index=d.index)
    out["gain"] = close / close.shift(1) - 1.0
    out["vol_ma5"] = d["volume"].astype(float).rolling(5).mean().shift(1)
    out["vol_ratio"] = d["volume"].astype(float) / out["vol_ma5"].replace(0, np.nan)
    out["ma5"] = close.rolling(5).mean()
    out["ma20"] = close.rolling(20).mean()
    out["ma60"] = close.rolling(60).mean()
    # 不含当日的前 N 日最高（shift(1) 后 rolling max）
    out["hi20"] = close.shift(1).rolling(20).max()
    out["hi60"] = close.shift(1).rolling(60).max()
    out["ma20_up"] = out["ma20"] > out["ma20"].shift(5)
    out["prev_gain"] = out["gain"].shift(1)
    return out


def sig_momentum_up(d):
    f = _f(d)
    return ((f["gain"] >= 0.04) & (f["gain"] <= 0.07)
            & (f["vol_ratio"] >= 1.5)).fillna(False).to_numpy(bool)


def sig_reversal_down(d):
    f = _f(d)
    return ((f["gain"] <= -0.02) & (f["gain"] >= -0.07)
            & (f["vol_ratio"] >= 1.5)).fillna(False).to_numpy(bool)


def sig_breakout_60(d):
    f = _f(d)
    return (d["close"].astype(float) > f["hi60"]).fillna(False).to_numpy(bool)


def sig_breakout_20(d):
    f = _f(d)
    return (d["close"].astype(float) > f["hi20"]).fillna(False).to_numpy(bool)


def sig_ma_bull(d):
    f = _f(d)
    return ((f["ma5"] > f["ma20"]) & (f["ma20"] > f["ma60"])).fillna(False).to_numpy(bool)


def sig_pullback_uptrend(d):
    f = _f(d)
    return (f["ma20_up"] & (f["gain"] <= 0) & (f["gain"] >= -0.03)
            & (f["vol_ratio"] <= 0.8)).fillna(False).to_numpy(bool)


def sig_shrink_after_up(d):
    f = _f(d)
    return ((f["prev_gain"] >= 0.03) & (f["gain"] <= 0) & (f["gain"] >= -0.02)
            & (f["vol_ratio"] <= 0.9)).fillna(False).to_numpy(bool)


def sig_low_vol_break(d):
    f = _f(d)
    vol = d["volume"].astype(float)
    v20 = vol.shift(1).rolling(20).std()
    v60 = vol.shift(1).rolling(60).std().replace(0, np.nan)
    quiet = (v20 / v60) < 0.8
    return (quiet & (d["close"].astype(float) > f["hi20"])).fillna(False).to_numpy(bool)


def _shrink_variant(prev_min: float, cur_lo: float, cur_hi: float,
                    vol_max: float | None):
    """缩量回踩族：前一日大涨 → 当日小幅回调且缩量。"""
    def f(d):
        x = _f(d)
        s = (x["prev_gain"] >= prev_min) & (x["gain"] >= cur_lo) & (x["gain"] <= cur_hi)
        if vol_max is not None:
            s &= (x["vol_ratio"] <= vol_max)
        return s.fillna(False).to_numpy(bool)
    return f


# ── 高原测试变体：若 alpha 真实，邻近参数应同样有效；只在单点成立则是挖掘巧合 ──
VARIANTS = {
    "shrink_base":    _shrink_variant(0.03, -0.02, 0.00, 0.9),
    "shrink_prev02":  _shrink_variant(0.02, -0.02, 0.00, 0.9),
    "shrink_prev05":  _shrink_variant(0.05, -0.02, 0.00, 0.9),
    "shrink_deep":    _shrink_variant(0.03, -0.03, 0.00, 0.9),
    "shrink_allowup": _shrink_variant(0.03, -0.02, 0.01, 0.9),
    "shrink_vol08":   _shrink_variant(0.03, -0.02, 0.00, 0.8),
    "shrink_vol10":   _shrink_variant(0.03, -0.02, 0.00, 1.0),
    "shrink_novol":   _shrink_variant(0.03, -0.02, 0.00, None),
}
SIGNALS = {
    "momentum_up": sig_momentum_up,
    "reversal_down": sig_reversal_down,
    "breakout_60": sig_breakout_60,
    "breakout_20": sig_breakout_20,
    "ma_bull": sig_ma_bull,
    "pullback_uptrend": sig_pullback_uptrend,
    "shrink_after_up": sig_shrink_after_up,
    "low_vol_break": sig_low_vol_break,
}
SIGNALS.update(VARIANTS)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=1200)
    ap.add_argument("--min-amount", type=float, default=2e7)
    ap.add_argument("--max-hold", type=int, default=20)
    ap.add_argument("--stop-loss", type=float, default=-1)
    ap.add_argument("--take-profit", type=float, default=-1)
    ap.add_argument("--init-cash", type=float, default=1_000_000)
    ap.add_argument("--random", type=int, default=5, help="每个信号的置换次数")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--split-date", default="2025-01-01",
                    help="样本内/外切分点；仅用于展示真实信号的分段表现")
    ap.add_argument("--only", default="", help="只跑指定信号，逗号分隔")
    a = ap.parse_args()

    con = duckdb.connect(str(DAILY_DB), read_only=True)
    names = load_names(con)
    book = load_book(con, a.min_amount, True, names)
    con.close()
    if a.limit > 0 and len(book) > a.limit:
        rng = np.random.default_rng(a.seed)
        keys = sorted(book)
        book = {k: book[k] for k in [keys[i] for i in
                                     sorted(rng.choice(len(keys), a.limit, replace=False))]}
    print(f"实跑 {len(book)} 只，持有<={a.max_hold}日，"
          f"止损{'关' if a.stop_loss <= 0 else a.stop_loss} "
          f"止盈{'关' if a.take_profit <= 0 else a.take_profit}\n")

    cfg = DailyConfig(init_cash=a.init_cash, max_hold_days=a.max_hold,
                      stop_loss=(a.stop_loss if a.stop_loss > 0 else None),
                      take_profit=(a.take_profit if a.take_profit > 0 else None))

    keys = [k for k in SIGNALS if (not a.only or k in a.only.split(","))]

    # 预计算信号（与成本无关，各置换复用）
    print("预计算信号 …")
    sig_cache = {}
    for name in keys:
        fn = SIGNALS[name]
        n = 0
        per = {}
        for sym, g in book.items():
            s = fn(g)
            if s.any():
                per[sym] = s
                n += int(s.sum())
        sig_cache[name] = per
        print(f"  {name:<20} 信号 {n:>7} 次，覆盖 {len(per)} 只")

    split = pd.Timestamp(a.split_date)

    def cut(res, after: bool) -> list:
        out = []
        for r in res:
            t = r["trades"]
            if not len(t):
                out.append(r)
                continue
            bd = pd.to_datetime(t["buy_date"])
            mask = bd >= split if after else bd < split
            out.append({**r, "trades": t[mask].reset_index(drop=True)})
        return out

    def run(per: dict, randomize: bool = False, rep: int = 0,
            with_split: bool = False):
        rng = np.random.default_rng(a.seed + 1000 * rep)
        res = []
        for sym, s in per.items():
            if randomize:
                k = int(s.sum())
                pool = np.flatnonzero(np.arange(len(book[sym])) >= 60)
                k = min(k, len(pool))
                s = np.zeros(len(book[sym]), dtype=bool)
                s[rng.choice(pool, size=k, replace=False)] = True
            res.append(backtest_daily(book[sym], s, symbol=sym,
                                      name=names.get(sym), cfg=cfg))
        if not with_split:
            return summarize(res, a.init_cash)
        return (summarize(res, a.init_cash),
                summarize(cut(res, False), a.init_cash),
                summarize(cut(res, True), a.init_cash))

    rows, t0 = [], time.time()
    for name in keys:
        real, ins, outs = run(sig_cache[name], with_split=True)
        rr = [run(sig_cache[name], True, i + 1) for i in range(a.random)]
        arr = np.array([m.get("net_per_trade", np.nan) for m in rr], dtype=float)
        mu, sd = float(arr.mean()), float(arr.std(ddof=1)) if len(arr) > 1 else 0.0
        v = float(real.get("net_per_trade", np.nan))
        z = (v - mu) / sd if sd > 0 else float("nan")
        better = int((arr < v).sum())
        rows.append({
            "signal": name, "n_trades": real.get("trades", 0),
            "real": v, "rand_mean": mu, "rand_sd": sd,
            "z": z, "pct": better / len(arr),
            "real_in": ins.get("net_per_trade", np.nan),
            "real_out": outs.get("net_per_trade", np.nan),
            "win": real.get("win_rate", np.nan),
            "hold": real.get("avg_hold_days", np.nan),
        })
        print(f"  {name:<20} 真实 {v:+.3%}（内 {rows[-1]['real_in']:+.3%} "
              f"外 {rows[-1]['real_out']:+.3%}）  随机 {mu:+.3%}±{sd:.3%}  "
              f"{format_z_line('stock_timing', z, better, len(arr))}"
              f"  ({time.time()-t0:.0f}s)")

    df = pd.DataFrame(rows).sort_values("z", ascending=False)
    csv = ROOT / "backtest" / "_alpha_screen.csv"
    df.to_csv(csv, index=False, encoding="utf-8-sig")

    print("\n" + "=" * 96)
    print("按 z 分数排序（判据 z>3 有真信号、|z|<2 等价于随机 —— 仅在 stock_timing 口径"
          "下成立；决策以 universe 为准）")
    print("=" * 96)
    show = df.copy()
    for c in ["real", "rand_mean", "rand_sd", "real_in", "real_out"]:
        show[c] = show[c].map(lambda v: f"{v:+.3%}" if pd.notna(v) else "  n/a")
    show["z"] = show["z"].map(lambda v: f"{v:+.2f}")
    show["pct"] = show["pct"].map(lambda v: f"{v:.0%}")
    show["win"] = show["win"].map(lambda v: f"{v:.3f}")
    print(show.to_string(index=False))
    print(f"\n完整结果 {csv}")
    print("\n口径：本脚本 z 为「个股择时」对照（打乱该股自己的信号日期），"
          "非选股 alpha 决策口径。")
    print(decision_banner())

    good = df[df["z"] > 3]
    print(f"\nz > 3 的信号（stock_timing 口径）：{len(good)}/{len(df)}"
          + (f"  → {', '.join(good['signal'])}" if len(good) else "  → 无一通过"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
