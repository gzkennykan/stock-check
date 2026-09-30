# -*- coding: utf-8 -*-
"""
信号有效性诊断：尾盘特征到底有没有预测力？

为什么要先做这个
----------------
直接跑回测得到"亏钱"只有两种可能：
  (a) 特征本身没有预测力（策略从根上不成立）
  (b) 特征有预测力，但被摩擦成本吃掉了（改下单方式可救）

不区分这两者就去调参，必然过拟合。本脚本绕开回测引擎，
直接统计「尾盘特征 → 次日收益」的横截面关系，一击致命。

做法
----
对每只股票的每一个交易日，取 14:30–14:55 尾盘窗口，算出：
  day_ret    当日涨幅（收盘/前收 - 1，前复权）
  vol_ratio  尾盘量能 / 当日均量
  above_vwap 尾盘是否站上日内 VWAP
然后看**次日**收益：
  fwd_oo  次日开盘 买入 → 再次日开盘 卖出（持有 1 个交易日，开→开）
  fwd_oc  次日开盘 买入 → 次日收盘 卖出（持有 1 日，开→收）
最后按 day_ret / vol_ratio 分 10 档，看收益是否单调 —— 单调才有真信号。

用法:
    python tools/diag_signal_edge.py --limit 400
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

from backtest.universe import load_names, load_universe  # noqa: E402

MIN_DB = ROOT / "data_cache" / "minute.duckdb"
DAILY_DB = ROOT / "data_cache" / "stock_system.duckdb"
COLS = "ts, trade_date, open, high, low, close, volume, amount"

WIN_START, WIN_END = "14:30", "14:55"


def per_stock(df: pd.DataFrame) -> pd.DataFrame:
    """把单只股票的 5m 前复权数据压缩成「每日一行」的特征 + 次日收益表。"""
    d = df.copy()
    d["ts"] = pd.to_datetime(d["ts"])
    d["trade_date"] = pd.to_datetime(d["trade_date"]).dt.date
    d = d.sort_values("ts").reset_index(drop=True)

    # 日内分钟序号（用于定位尾盘窗口）
    hm = d["ts"].dt.hour * 60 + d["ts"].dt.minute
    win = (hm >= 14 * 60 + 30) & (hm <= 14 * 60 + 55)

    g = d.groupby("trade_date")
    # 当日收盘（最后一根）、当日 VWAP、当日均量
    day_close = g["close"].last()
    day_amount = g["amount"].sum()
    day_volume = g["volume"].sum()
    day_open = g["open"].first()
    vwap = day_amount / day_volume.replace(0, np.nan)

    winbars = d[win]
    wg = winbars.groupby("trade_date")
    win_vol = wg["volume"].mean()
    n_bar = g["volume"].count()

    out = pd.DataFrame({
        "trade_date": day_close.index,
        "day_ret": day_close.values / day_close.shift(1).values - 1.0,
        "day_open": day_open.values,
        "day_close": day_close.values,
        "above_vwap": (day_close.values > vwap.reindex(day_close.index).values).astype(int),
        "vol_ratio": (win_vol / (day_volume / n_bar)).reindex(day_close.index).values,
    }).reset_index(drop=True)

    # 次日 / 再次日的开盘、次日收盘（严格用「未来」数据，这里只做诊断，不是信号生成）
    nxt_open = out["day_open"].shift(-1)
    nxt2_open = out["day_open"].shift(-2)
    nxt_close = out["day_close"].shift(-1)
    out["fwd_oo"] = nxt2_open / nxt_open - 1.0      # 次日开盘买，再次日开盘卖
    out["fwd_oc"] = nxt_close / nxt_open - 1.0      # 次日开盘买，次日收盘卖
    out["gap"] = nxt_open / out["day_close"] - 1.0  # 隔夜跳空
    return out


def bucket_report(t: pd.DataFrame, by: str, label: str) -> None:
    t = t.dropna(subset=[by, "fwd_oo", "fwd_oc"])
    if len(t) < 100:
        print(f"  [{label}] 样本不足")
        return
    try:
        t = t.copy()
        t["b"] = pd.qcut(t[by], 10, duplicates="drop")
    except Exception:
        return
    agg = t.groupby("b", observed=True).agg(
        n=("fwd_oo", "size"),
        fwd_oo=("fwd_oo", "mean"),
        fwd_oc=("fwd_oc", "mean"),
        gap=("gap", "mean"),
        win=("fwd_oo", lambda s: float((s > 0).mean())),
    )
    print(f"\n  ── 按 {label} 分 10 档 ──")
    print(f"    {'档位':<22}{'样本':>7}{'开→开(次日)':>13}{'开→收(次日)':>13}"
          f"{'隔夜跳空':>11}{'胜率':>8}")
    for ix, r in agg.iterrows():
        print(f"    {str(ix):<22}{int(r['n']):>7}{r['fwd_oo']:>+12.4%}{r['fwd_oc']:>+12.4%}"
              f"{r['gap']:>+10.4%}{r['win']:>8.1%}")
    # 单调性：首尾档之差，以及 Spearman 相关
    lo = float(agg["fwd_oo"].iloc[0])
    hi = float(agg["fwd_oo"].iloc[-1])
    rho = float(t[by].corr(t["fwd_oo"], method="spearman"))
    print(f"    最低档 {lo:+.4%} → 最高档 {hi:+.4%}   差 {hi - lo:+.4%}   "
          f"Spearman ρ({label}, 次日开→开) = {rho:+.4f}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=400)
    ap.add_argument("--period", default="5m")
    ap.add_argument("--min-amount", type=float, default=2e7)
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args()

    con = duckdb.connect(str(MIN_DB), read_only=True)
    names = load_names(DAILY_DB)
    pairs = load_universe(con, period=a.period, min_avg_amount=a.min_amount,
                          names=names, verbose=True)
    if a.limit > 0 and len(pairs) > a.limit:
        rng = np.random.default_rng(a.seed)
        pairs = [pairs[i] for i in sorted(rng.choice(len(pairs), a.limit, replace=False))]

    t0 = time.time()
    frames = []
    for i, (mkt, sym) in enumerate(pairs):
        q = con.execute(f"""SELECT {COLS} FROM min_kline_qfq
                            WHERE market=? AND symbol=? AND period=? ORDER BY ts""",
                        [mkt, sym, a.period]).fetchdf()
        if len(q) < 100:
            continue
        f = per_stock(q)
        f["symbol"], f["market"] = sym, mkt
        frames.append(f)
        if (i + 1) % 500 == 0:
            print(f"  ... {i+1}/{len(pairs)} ({time.time()-t0:.0f}s)")
    con.close()

    t = pd.concat(frames, ignore_index=True)
    t.to_csv(ROOT / "backtest" / "_diag_panel.csv", index=False, encoding="utf-8-sig")
    print(f"\n面板：{len(t)} 行 / {t['symbol'].nunique()} 只 / "
          f"{t['trade_date'].nunique()} 个交易日   耗时 {time.time()-t0:.0f}s")

    print("\n=== 全样本基准 ===")
    v = t.dropna(subset=["fwd_oo", "fwd_oc"])
    print(f"  次日开→开 均值 {v['fwd_oo'].mean():+.4%}  中位 {v['fwd_oo'].median():+.4%}  "
          f"胜率 {(v['fwd_oo'] > 0).mean():.1%}")
    print(f"  次日开→收 均值 {v['fwd_oc'].mean():+.4%}  中位 {v['fwd_oc'].median():+.4%}  "
          f"胜率 {(v['fwd_oc'] > 0).mean():.1%}")
    print(f"  隔夜跳空 均值 {v['gap'].mean():+.4%}")

    print("\n=== 特征分层 ===")
    bucket_report(t, "day_ret", "当日涨幅")
    bucket_report(t, "vol_ratio", "尾盘量比")
    print()
    sub = t[t["above_vwap"] == 1]
    base = t[t["above_vwap"] == 0]
    print(f"  站上VWAP    n={len(sub):6d}  次日开→开 {sub['fwd_oo'].mean():+.4%}")
    print(f"  未站上VWAP  n={len(base):6d}  次日开→开 {base['fwd_oo'].mean():+.4%}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
