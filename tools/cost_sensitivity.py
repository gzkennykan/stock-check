# -*- coding: utf-8 -*-
"""
成本敏感性分析：这策略到底差多少才够本？

背景
----
上一轮实测（300 只 A 股、70 个交易日）：
  - 随机在尾盘买（同窗口、同信号数）毛收益 -0.2197% ± 0.0505%
  - 真实策略毛收益 +0.0736%         → 差额 ≈ +0.29%/笔（置换检验 z = 5.80）
  - 但净收益仍为负：alpha 填不平摩擦

⚠️ 该 z=5.80 的口径是 **个股择时 | stock_timing**（随机信号取该股自身的尾盘 bar，
见 tools/run_minute_backtest.py:122-128），测的是个股择时，**不是**「选这只股」的
选股 alpha。选股 alpha 的唯一决策口径是组合层 universe 对照
（+0.0818%/笔，z=+2.48）；见 analysis/significance.py::CONTROL_MODES。

摩擦的构成（以 100 万全额买入、佣金万三、滑点 0.1% 计）：
  手续费 0.112%（佣金双边 0.06% + 印花税 0.05% + 过户费 0.002%）
  滑点   0.200%（双边各 0.1%）
  合计   0.312%

问题：中信证券的散户默认佣金常在万 2.5~万 3，但**可以谈到万 1 甚至更低**；
      滑点 0.1%（1 跳）对日均成交 2 亿以上的票也偏保守。
      把这两项换成你能实际拿到的水平，策略是否就够本了？

本脚本直接回答这个问题。

用法:
    python tools/cost_sensitivity.py --limit 300
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import duckdb  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

import backtest.minute_model as mm  # noqa: E402
from backtest.minute_engine import MinuteConfig, backtest_symbol, summarize  # noqa: E402
from backtest.universe import load_names, load_universe  # noqa: E402
from strategies.minute_close_momentum import generate_signals  # noqa: E402

MIN_DB = ROOT / "data_cache" / "minute.duckdb"
DAILY_DB = ROOT / "data_cache" / "stock_system.duckdb"
COLS = "ts, trade_date, open, high, low, close, volume, amount"

# 佣金档位（万三 = 0.0003）
COMM_GRID = [0.0003, 0.0002, 0.0001, 0.00005]
# 滑点档位（0.001 = 1 跳）
SLIP_GRID = [0.001, 0.0005, 0.0002]

# 用参数扫描里毛收益最好的一组（样本内+外都看，这里只做成本敏感性）
BEST = {"min_gain": 0.005, "vol_mult": 3.0, "max_hold": 3,
        "stop_loss": 0.03, "take_profit": 0.05}
DEFAULT = {"min_gain": 0.005, "vol_mult": 1.5, "max_hold": 3,
           "stop_loss": 0.03, "take_profit": 0.05}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=300)
    ap.add_argument("--period", default="5m")
    ap.add_argument("--min-amount", type=float, default=2e7)
    ap.add_argument("--init-cash", type=float, default=1_000_000)
    ap.add_argument("--split", type=float, default=0.5)
    ap.add_argument("--seed", type=int, default=42)
    a = ap.parse_args()

    con = duckdb.connect(str(MIN_DB), read_only=True)
    names = load_names(DAILY_DB)
    pairs = load_universe(con, period=a.period, min_avg_amount=a.min_amount, names=names)
    if a.limit > 0 and len(pairs) > a.limit:
        rng = np.random.default_rng(a.seed)
        pairs = [pairs[i] for i in sorted(rng.choice(len(pairs), a.limit, replace=False))]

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
    print(f"载入 {len(book)} 只")

    ds = sorted({d for raw, _ in book.values()
                 for d in pd.to_datetime(raw["trade_date"]).dt.date.unique()})
    split_date = pd.Timestamp(ds[int(len(ds) * a.split)])
    print(f"切分点 {split_date}（内 {int(len(ds)*a.split)} / 外 {len(ds)-int(len(ds)*a.split)}）\n")

    # 信号只依赖 qfq 价与参数，与成本无关 → 预计算一次，各成本档复用
    sig_cache = {}
    for key, params in (("best", BEST), ("default", DEFAULT)):
        for (mkt, sym), (raw, qfq) in book.items():
            s = np.asarray(generate_signals(qfq, {k: v for k, v in params.items()
                                                  if k in ("min_gain", "vol_mult")}), dtype=bool)
            if s.any():
                sig_cache[(key, mkt, sym)] = s
    print(f"信号预计算完成（best {sum(1 for k in sig_cache if k[0]=='best')} 只，"
          f"default {sum(1 for k in sig_cache if k[0]=='default')} 只）\n")

    def run(key, params, comm, slip, after: bool | None = None):
        mm.COMMISSION_RATE = comm          # 覆盖 config.py 的费率（诊断用）
        cfg = MinuteConfig(init_cash=a.init_cash, max_hold_days=params["max_hold"],
                           stop_loss=params["stop_loss"], take_profit=params["take_profit"],
                           slippage=slip)
        res = []
        for (k, mkt, sym), sig in sig_cache.items():
            if k != key:
                continue
            raw = book[(mkt, sym)][0]
            out = backtest_symbol(raw, sig, symbol=sym, market=mkt,
                                  name=names.get(sym), cfg=cfg)
            t = out["trades"]
            if after is not None and len(t):
                bd = pd.to_datetime(t["buy_date"])
                t = t[(bd >= split_date) if after else (bd < split_date)].reset_index(drop=True)
                out = {**out, "trades": t}
            res.append(out)
        return summarize(res, a.init_cash)

    orig_comm = mm.COMMISSION_RATE
    rows = []
    try:
        for key, params in (("best", BEST), ("default", DEFAULT)):
            for comm in COMM_GRID:
                for slip in SLIP_GRID:
                    full = run(key, params, comm, slip)
                    ins = run(key, params, comm, slip, after=False)
                    outs = run(key, params, comm, slip, after=True)

                    def net(m):
                        return (m["total_pnl"] / m["trades"] / a.init_cash) if m.get("trades") else np.nan

                    rows.append({
                        "params": key, "commission": comm, "slippage": slip,
                        "friction": comm * 2 + 0.0005 + 0.00001 * 2 + slip * 2,
                        "n": full.get("trades", 0),
                        "gross": full.get("avg_ret", np.nan),
                        "net_all": net(full), "net_in": net(ins), "net_out": net(outs),
                        "n_out": outs.get("trades", 0),
                    })
                    print(f"  {key:<8} 佣金{comm*1e4:.1f}‱ 滑点{slip*1e3:.1f}‰ | "
                          f"摩擦{rows[-1]['friction']:.3%} | 毛{full.get('avg_ret', np.nan):+.3%} "
                          f"净{full.get('total_pnl', 0) / max(rows[-1]['n'], 1) / a.init_cash:+.3%} | "
                          f"外净{net(outs):+.3%}")
    finally:
        mm.COMMISSION_RATE = orig_comm

    df = pd.DataFrame(rows)
    out_csv = ROOT / "backtest" / "_cost_sensitivity.csv"
    df.to_csv(out_csv, index=False, encoding="utf-8-sig")

    print("\n" + "=" * 92)
    print(f"成本敏感性（单笔净收益，{a.init_cash:,.0f} 本金、全额买入）")
    print("=" * 92)
    show = df.copy()
    for c in ["friction", "gross", "net_all", "net_in", "net_out"]:
        show[c] = show[c].map(lambda v: f"{v:+.3%}" if pd.notna(v) else "  n/a")
    show["commission"] = show["commission"].map(lambda v: f"{v*1e4:.1f}‱")
    show["slippage"] = show["slippage"].map(lambda v: f"{v*1e3:.1f}‰")
    print(show.to_string(index=False))
    print(f"\n完整结果 {out_csv}")

    pos = df[df["net_out"] > 0]
    print(f"\n样本外净收益为正的成本组合：{len(pos)}/{len(df)}")
    if len(pos):
        b = pos.sort_values("net_out", ascending=False).iloc[0]
        print(f"  最好：{b['params']} 佣金{b['commission']*1e4:.1f}‱ "
              f"滑点{b['slippage']*1e3:.1f}‰ → 样本外 {b['net_out']:+.3%}/笔")
        print("  ⚠️ 这是「需要多便宜的成本才够本」，不是策略已经赚钱。")
    else:
        print("  → 即便按最乐观的成本（万 0.5 佣金 + 0.2‰ 滑点）样本外仍为负。")
        print("    说明缺口不只是成本，信号超额（个股择时口径 | stock_timing）本身也不够。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
