# -*- coding: utf-8 -*-
"""
日线策略参数扫描（带样本内 / 样本外切分）。

铁律（沿用分钟版的教训）
------------------------
1. **只能按样本外排序选参数**。按全样本挑"最优"必然过拟合 ——
   分钟版就是在这里栽的：样本内 +0.313%/笔，同一组样本外 −0.276%/笔。
2. 样本外为负的一律不上线。
3. 单笔净收益 = total_pnl / 笔数 / 本金。来回摩擦约 0.312%，
   但持仓 5~20 日时它已被摊薄到每天 0.02%~0.06%，不再是主要矛盾。

用法:
    python tools/sweep_daily_params.py --limit 600
    python tools/sweep_daily_params.py --limit 0 --split-date 2025-01-01
"""
from __future__ import annotations

import argparse
import itertools
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import duckdb  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from backtest.daily_data import load_book, load_names  # noqa: E402
from backtest.daily_engine import DailyConfig, backtest_daily, summarize  # noqa: E402
from strategies.daily_momentum import generate_signals  # noqa: E402

DAILY_DB = ROOT / "data_cache" / "stock_system.duckdb"

# ── 扫描网格 ──
GRID_MIN_GAIN = [0.01, 0.02, 0.04]
GRID_VOL_MULT = [1.5, 2.5]
GRID_MAX_HOLD = [5, 10, 20]
GRID_EXIT = [(0.08, 0.15), (0.05, 0.10), (None, None)]   # (止损, 止盈)
GRID_MA = [False, True]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=600)
    ap.add_argument("--min-amount", type=float, default=2e7)
    ap.add_argument("--init-cash", type=float, default=1_000_000)
    ap.add_argument("--split-date", default="2025-01-01")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--top", type=int, default=25)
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
    split = pd.Timestamp(a.split_date)
    print(f"实跑 {len(book)} 只，切分点 {a.split_date}\n")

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

    def run(mg, vm, mh, sl, tp, above_ma):
        params = {"min_gain": mg, "vol_mult": vm, "require_above_ma": above_ma}
        cfg = DailyConfig(init_cash=a.init_cash, max_hold_days=mh,
                          stop_loss=sl, take_profit=tp)
        res = []
        for sym, g in book.items():
            sig = generate_signals(g, params)
            if not sig.any():
                continue
            res.append(backtest_daily(g, sig, symbol=sym, name=names.get(sym), cfg=cfg))
        return res

    combos = list(itertools.product(GRID_MIN_GAIN, GRID_VOL_MULT, GRID_MAX_HOLD,
                                    GRID_EXIT, GRID_MA))
    print(f"网格 {len(combos)} 组\n")
    rows, t0 = [], time.time()
    for i, (mg, vm, mh, (sl, tp), ma) in enumerate(combos, 1):
        res = run(mg, vm, mh, sl, tp, ma)
        full = summarize(res, a.init_cash)
        ins = summarize(cut(res, False), a.init_cash)
        outs = summarize(cut(res, True), a.init_cash)

        def net(m):
            return m.get("net_per_trade", np.nan) if m.get("trades") else np.nan

        rows.append({
            "min_gain": mg, "vol_mult": vm, "max_hold": mh,
            "stop": sl, "tp": tp, "ma20": ma,
            "n_all": full.get("trades", 0), "net_all": net(full),
            "n_in": ins.get("trades", 0), "net_in": net(ins),
            "n_out": outs.get("trades", 0), "net_out": net(outs),
            "win_out": outs.get("win_rate", np.nan),
            "hold_out": outs.get("avg_hold_days", np.nan),
        })
        r = rows[-1]
        print(f"  [{i:>3}/{len(combos)}] gain>={mg:<5} vol×{vm:<4} hold={mh:<3} "
              f"sl={sl} tp={tp} ma={int(ma)} | 全{r['n_all']:>6}笔 {r['net_all']:+.3%} | "
              f"外{r['n_out']:>5}笔 {r['net_out']:+.3%}  ({time.time()-t0:.0f}s)")

    df = pd.DataFrame(rows)
    csv = ROOT / "backtest" / "_daily_param_sweep.csv"
    df.to_csv(csv, index=False, encoding="utf-8-sig")

    print("\n" + "=" * 100)
    print("按【样本外】单笔净收益排序（能上线与否只看这一列）")
    print("=" * 100)
    show = df.sort_values("net_out", ascending=False).head(a.top).copy()
    for c in ["net_all", "net_in", "net_out"]:
        show[c] = show[c].map(lambda v: f"{v:+.3%}" if pd.notna(v) else "  n/a")
    show["win_out"] = show["win_out"].map(lambda v: f"{v:.3f}" if pd.notna(v) else "n/a")
    show["stop"] = show["stop"].map(lambda v: "None" if pd.isna(v) else f"{v:.2f}")
    show["tp"] = show["tp"].map(lambda v: "None" if pd.isna(v) else f"{v:.2f}")
    print(show.to_string(index=False))
    print(f"\n完整结果 {csv}")

    pos = int((df["net_out"] > 0).sum())
    print(f"\n样本外为正：{pos}/{len(df)} 组")
    both = df[(df["net_in"] > 0) & (df["net_out"] > 0)]
    print(f"样本内 + 样本外同时为正：{len(both)} 组"
          + (f"  最佳样本外 {both['net_out'].max():+.3%}" if len(both) else ""))
    if len(both):
        b = both.sort_values("net_out", ascending=False).iloc[0]
        print(f"\n推荐候选：gain>={b['min_gain']} vol×{b['vol_mult']} hold={b['max_hold']} "
              f"sl={b['stop']} tp={b['tp']} ma20={b['ma20']}")
        print(f"  全样本 {b['net_all']:+.3%}/笔   样本内 {b['net_in']:+.3%}   "
              f"样本外 {b['net_out']:+.3%}（{int(b['n_out'])} 笔）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
