# -*- coding: utf-8 -*-
"""
分钟策略参数扫描（带样本内 / 样本外切分）。

铁律
----
1. **只能按样本外排序选参数**。按全样本挑出来的"最优"必然是过拟合。
2. 样本内选、样本外验；样本外为负的一律不上线。
3. 单笔净收益 = total_pnl / 笔数 / 本金。摩擦成本约 0.31%（来回），
   毛 alpha 必须明显高于它才有意义。

用法:
    python tools/sweep_minute_params.py --limit 300
    python tools/sweep_minute_params.py --limit 600 --min-amount 5e7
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

from backtest.minute_engine import MinuteConfig, backtest_symbol, summarize  # noqa: E402
from backtest.universe import load_names, load_universe  # noqa: E402
from strategies.minute_close_momentum import generate_signals  # noqa: E402

MIN_DB = ROOT / "data_cache" / "minute.duckdb"
DAILY_DB = ROOT / "data_cache" / "stock_system.duckdb"
COLS = "ts, trade_date, open, high, low, close, volume, amount"

# 扫描网格
GRID_MIN_GAIN = [0.005, 0.015, 0.030]
GRID_VOL_MULT = [1.2, 2.0, 3.0]
GRID_MAX_HOLD = [1, 2, 3]
GRID_EXIT = [(0.03, 0.05), (0.02, 0.04)]   # (止损, 止盈)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=300)
    ap.add_argument("--period", default="5m")
    ap.add_argument("--min-amount", type=float, default=2e7)
    ap.add_argument("--init-cash", type=float, default=1_000_000)
    ap.add_argument("--split", type=float, default=0.5)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--top", type=int, default=20)
    a = ap.parse_args()

    con = duckdb.connect(str(MIN_DB), read_only=True)
    names = load_names(DAILY_DB)
    pairs = load_universe(con, period=a.period, min_avg_amount=a.min_amount,
                          names=names, verbose=True)
    if a.limit > 0 and len(pairs) > a.limit:
        rng = np.random.default_rng(a.seed)
        pairs = [pairs[i] for i in sorted(rng.choice(len(pairs), a.limit, replace=False))]

    t0 = time.time()
    book = {}
    for mkt, sym in pairs:
        raw = con.execute(f"""SELECT {COLS} FROM min_kline
                              WHERE market=? AND symbol=? AND period=? ORDER BY ts""",
                          [mkt, sym, a.period]).fetchdf()
        if len(raw) < 50:
            continue
        qfq = con.execute(f"""SELECT {COLS} FROM min_kline_qfq
                              WHERE market=? AND symbol=? AND period=? ORDER BY ts""",
                          [mkt, sym, a.period]).fetchdf()
        book[(mkt, sym)] = (raw, qfq)
    con.close()
    print(f"载入 {len(book)} 只，耗时 {time.time()-t0:.0f}s")

    ds = sorted({d for raw, _ in book.values()
                 for d in pd.to_datetime(raw["trade_date"]).dt.date.unique()})
    k = int(len(ds) * a.split)
    split_date = pd.Timestamp(ds[k]) if len(ds) >= 10 else None
    print(f"交易日 {len(ds)}，切分点 {split_date}（内 {k} / 外 {len(ds)-k}）\n")

    def run(params: dict, max_hold: int, sl: float, tp: float) -> list:
        cfg = MinuteConfig(init_cash=a.init_cash, max_hold_days=max_hold,
                           stop_loss=sl, take_profit=tp)
        out = []
        for (mkt, sym), (raw, qfq) in book.items():
            sig = generate_signals(qfq, params)
            if not np.asarray(sig).any():
                continue
            out.append(backtest_symbol(raw, sig, symbol=sym, market=mkt,
                                       name=names.get(sym), cfg=cfg))
        return out

    def cut(res, after: bool) -> list:
        out = []
        for r in res:
            t = r["trades"]
            if not len(t):
                out.append(r)
                continue
            bd = pd.to_datetime(t["buy_date"])
            mask = bd >= split_date if after else bd < split_date
            out.append({**r, "trades": t[mask].reset_index(drop=True)})
        return out

    rows = []
    combos = list(itertools.product(GRID_MIN_GAIN, GRID_VOL_MULT,
                                    GRID_MAX_HOLD, GRID_EXIT))
    print(f"网格 {len(combos)} 组，预计 {len(combos) * 8:.0f}s\n")
    for i, (mg, vm, mh, (sl, tp)) in enumerate(combos, 1):
        params = {"min_gain": mg, "vol_mult": vm}
        res = run(params, mh, sl, tp)
        full = summarize(res, a.init_cash)
        ins = summarize(cut(res, False), a.init_cash)
        outs = summarize(cut(res, True), a.init_cash)

        def net(m):
            return (m["total_pnl"] / m["trades"] / a.init_cash) if m.get("trades") else np.nan

        rows.append({
            "min_gain": mg, "vol_mult": vm, "max_hold": mh,
            "stop": sl, "tp": tp,
            "n_all": full.get("trades", 0),
            "net_all": net(full), "gross_all": full.get("avg_ret", np.nan),
            "n_in": ins.get("trades", 0), "net_in": net(ins),
            "n_out": outs.get("trades", 0), "net_out": net(outs),
            "win_out": outs.get("win_rate", np.nan),
            "hold_out": outs.get("avg_hold_days", np.nan),
        })
        print(f"  [{i:>2}/{len(combos)}] gain>{mg:<6} vol×{vm:<4} hold={mh} "
              f"sl={sl} tp={tp:<5} | 全 {rows[-1]['n_all']:>5}笔 "
              f"净{rows[-1]['net_all']:+.3%} | 外 {rows[-1]['n_out']:>5}笔 "
              f"净{rows[-1]['net_out']:+.3%}")

    df = pd.DataFrame(rows)
    out_csv = ROOT / "backtest" / "_param_sweep.csv"
    df.to_csv(out_csv, index=False, encoding="utf-8-sig")

    print("\n" + "=" * 96)
    print("按【样本外】单笔净收益排序（这才是能上线与否的依据）")
    print("=" * 96)
    top = df.sort_values("net_out", ascending=False).head(a.top)
    show = top.copy()
    for c in ["net_all", "gross_all", "net_in", "net_out"]:
        show[c] = show[c].map(lambda v: f"{v:+.3%}" if pd.notna(v) else "  n/a")
    show["win_out"] = show["win_out"].map(lambda v: f"{v:.3f}" if pd.notna(v) else "n/a")
    print(show.to_string(index=False))
    print(f"\n完整结果 {out_csv}")

    pos = int((df["net_out"] > 0).sum())
    print(f"\n样本外净收益为正的组合：{pos}/{len(df)}")
    if pos == 0:
        print("→ 没有任何参数能让样本外赚钱。这不是调参问题，是策略/摩擦的问题。")

    # 一致性：样本内外同号才可信
    both = df[(df["net_in"] > 0) & (df["net_out"] > 0)]
    print(f"样本内 + 样本外同时为正：{len(both)} 组"
          + (f"  → {both['net_out'].max():+.3%}（最佳）" if len(both) else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
