# -*- coding: utf-8 -*-
"""
市场状态（regime）诊断：策略亏钱，是选股不行，还是被大盘 β 拖垮的？

背景
----
diag_signal_edge 已给出两个关键事实：
  1. 这 70 天里「随机买一只持有 1 天」平均亏 0.19%（开→开）—— 大盘本身在跌
  2. 尾盘特征对次日收益的 Spearman ρ ≈ 0 —— 单看特征没有线性预测力

但 run_minute_backtest 的**置换检验**却显示策略相对随机有 +0.29%/笔的超额
（z=5.8；口径 = 个股择时 | stock_timing，随机池取该股自身尾盘 bar —— 见
analysis/significance.py::CONTROL_MODES）。它测的是**个股择时**（该股回踩日买
vs 该股随机日买），**不是**「选此股 vs 随机股」的选股 alpha（唯一决策口径是
universe 对照）。两者合起来只说明：该股择时确有超额，但抵不过市场 β。

本脚本验证「加市场状态过滤能不能救活策略」。

方法（全部离线，基于 diag_signal_edge 产出的面板，秒级）
--------------------------------------------------
1. 用面板里的 day_ret / vol_ratio / above_vwap / day_open / day_close
   **离线重建**尾盘动量信号（与策略定义一致）
2. 市场状态 = 当日全样本 day_ret 的中位数（横截面，抗个股极端值）
3. 按市场状态分 5 档，分别统计：
   - 基准：该状态下**所有股票**的次日开→开收益
   - 信号：该状态下**信号股**的次日开→开收益
   - 差值 = 该状态下的信号股超额
4. 若信号股超额在某些状态下显著为正，说明 regime filter 有价值

⚠️ 口径：上面这个「差值」是**信号股相对当时全样本基准的超额**，属**非置换对照**
   （不换股票池、无随机化），因此**不构成**「选股 alpha」，不可与 universe 口径的
   +0.0818%/笔混用（见 analysis/significance.py::CONTROL_MODES）。

用法:
    python tools/diag_market_regime.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

PANEL = ROOT / "backtest" / "_diag_panel.csv"

# 与 strategies/minute_close_momentum.DEFAULT_PARAMS 保持一致
MIN_GAIN, MAX_GAIN, VOL_MULT = 0.005, 0.060, 1.5


def main() -> int:
    if not PANEL.exists():
        print(f"缺少面板，先跑：python tools/diag_signal_edge.py --limit 400")
        return 1
    t = pd.read_csv(PANEL, dtype={"symbol": str})
    print(f"面板 {len(t)} 行 / {t['symbol'].nunique()} 只 / {t['trade_date'].nunique()} 天")

    # ── 离线重建信号 ──
    t["red"] = (t["day_close"] > t["day_open"]).astype(int)
    t["sig"] = (
        (t["day_ret"] >= MIN_GAIN) & (t["day_ret"] <= MAX_GAIN)
        & (t["vol_ratio"] >= VOL_MULT) & (t["above_vwap"] == 1) & (t["red"] == 1)
    ).astype(int)
    print(f"重建信号 {int(t['sig'].sum())} 个（占 {t['sig'].mean():.1%}）")

    # ── 市场状态：当日横截面涨幅中位数 ──
    mkt = t.groupby("trade_date")["day_ret"].median().rename("mkt_ret")
    t = t.merge(mkt, on="trade_date", how="left")

    print("\n=== 市场状态分布 ===")
    print(f"  日度市场收益中位数：均值 {mkt.mean():+.4%}  中位 {mkt.median():+.4%}  "
          f"标准差 {mkt.std():.4%}")
    print(f"  上涨日 {(mkt > 0).sum()} / 下跌日 {(mkt <= 0).sum()}  "
          f"（共 {len(mkt)} 天）")

    # ── 分档 ──
    t = t.dropna(subset=["fwd_oo", "mkt_ret"])
    t["regime"] = pd.qcut(t["mkt_ret"], 5, duplicates="drop")

    print("\n=== 按市场状态分 5 档 ===")
    print(f"  {'市场状态(当日横截面涨幅)':<28}{'天数':>5}{'基准次日收益':>13}"
          f"{'信号股次日收益':>14}{'信号股超额':>11}{'信号数':>8}{'信号胜率':>9}")
    rows = []
    for rg, g in t.groupby("regime", observed=True):
        base = g["fwd_oo"].mean()
        s = g[g["sig"] == 1]
        sig_r = s["fwd_oo"].mean() if len(s) else np.nan
        rows.append((str(rg), g["trade_date"].nunique(), base, sig_r,
                     sig_r - base if len(s) else np.nan, len(s),
                     float((s["fwd_oo"] > 0).mean()) if len(s) else np.nan))
    for rg, nd, base, sr, excess, ns, wr in rows:
        sr_s = f"{sr:+.4%}" if pd.notna(sr) else "   n/a"
        al_s = f"{excess:+.4%}" if pd.notna(excess) else "   n/a"
        wr_s = f"{wr:.1%}" if pd.notna(wr) else "  n/a"
        print(f"  {rg:<28}{nd:>5}{base:>+12.4%}{sr_s:>14}{al_s:>11}{ns:>8}{wr_s:>9}")

    print("\n=== 结论判据 ===")
    pos = [r for r in rows if pd.notna(r[4]) and r[4] > 0]
    print(f"  信号股超额为正的市场状态：{len(pos)}/{len(rows)} 档")
    strong = [r for r in rows if pd.notna(r[4]) and r[4] > 0.003]
    print(f"  信号股超额 > +0.30%（能覆盖来回摩擦）的状态：{len(strong)} 档")
    if strong:
        for r in strong:
            print(f"    → {r[0]}  超额 {r[4]:+.4%}  （{r[5]} 个信号）")

    # ── 若只在上半区市场状态开仓 ──
    thr = float(mkt.median())
    hi = t[t["mkt_ret"] > thr]
    lo = t[t["mkt_ret"] <= thr]
    print(f"\n=== 只在市场偏强（> 中位 {thr:+.4%}）的日子开仓 ===")
    for nm, sub in (("偏强日", hi), ("偏弱日", lo)):
        s = sub[sub["sig"] == 1]
        b = sub["fwd_oo"].mean()
        sr = s["fwd_oo"].mean() if len(s) else np.nan
        print(f"  {nm}: 基准 {b:+.4%}   信号股 {sr:+.4%}   超额 {sr - b:+.4%}   "
              f"信号 {len(s)} 个，胜率 {(s['fwd_oo'] > 0).mean():.1%}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
