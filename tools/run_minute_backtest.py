# -*- coding: utf-8 -*-
"""
分钟级回测跑批入口（形态 A：尾盘买入 + T+1 卖出）。

设计原则
--------
1. 标的池必须先过 backtest.universe（剔除指数/ETF/可转债/B股/ST），否则统计被污染。
2. 默认做**样本内 / 样本外切分**：分钟数据只有 ~70 个交易日，
   在同一段上既调参又看结果必然过拟合；后半段是不曾参与调参的独立验证。
3. 摩擦成本按 config.py 真实口径计，滑点 0.1%（1 跳）。
   毛收益若低于 ~0.31% 的来回摩擦，策略就是不赚钱 —— 不要靠调参把它"救"回来。

用法:
    python tools/run_minute_backtest.py --limit 300
    python tools/run_minute_backtest.py --limit 0              # 全市场 A 股
    python tools/run_minute_backtest.py --limit 0 --min-amount 5e7
    python tools/run_minute_backtest.py --max-hold 1 --stop-loss 0.02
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

from analysis.significance import control_label, decision_banner, format_z_line  # noqa: E402
from backtest.minute_engine import MinuteConfig, backtest_symbol, summarize  # noqa: E402
from backtest.universe import load_names, load_universe  # noqa: E402
from strategies.minute_close_momentum import generate_signals  # noqa: E402

MIN_DB = ROOT / "data_cache" / "minute.duckdb"
DAILY_DB = ROOT / "data_cache" / "stock_system.duckdb"
COLS = "ts, trade_date, open, high, low, close, volume, amount"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=300, help="抽样股票数，0=全部 A 股")
    ap.add_argument("--period", default="5m")
    ap.add_argument("--symbols", default="", help="逗号分隔指定代码，优先于 --limit")
    ap.add_argument("--max-hold", type=int, default=3)
    ap.add_argument("--stop-loss", type=float, default=0.03)
    ap.add_argument("--take-profit", type=float, default=0.05)
    ap.add_argument("--init-cash", type=float, default=1_000_000)
    ap.add_argument("--min-amount", type=float, default=2e7,
                    help="日均成交额下限（元），0=不过滤")
    ap.add_argument("--include-st", action="store_true", help="不剔除 ST")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--split", type=float, default=0.5,
                    help="样本内占比，按交易日切分；0=不切分")
    ap.add_argument("--random-control", type=int, default=0, metavar="N",
                    help="置换检验：随机信号重复 N 次做对照（同样数量、同一尾盘时段）")
    a = ap.parse_args()

    con = duckdb.connect(str(MIN_DB), read_only=True)
    names = load_names(DAILY_DB)

    if a.symbols:
        pairs = []
        for s in a.symbols.split(","):
            s = s.strip().zfill(6)
            mkt = ("sh" if s[:3] in ("600", "601", "603", "605", "688", "689")
                   else "bj" if s[:2] in ("43", "83", "87", "88", "92") else "sz")
            pairs.append((mkt, s))
        print(f"指定标的 {len(pairs)} 只")
    else:
        pairs = load_universe(con, period=a.period, exclude_st=not a.include_st,
                              min_avg_amount=a.min_amount, names=names, verbose=True)
        if a.limit > 0 and len(pairs) > a.limit:
            rng = np.random.default_rng(a.seed)
            sel = rng.choice(len(pairs), size=a.limit, replace=False)
            pairs = [pairs[i] for i in sorted(sel)]
    print(f"实跑样本 {len(pairs)} 只，周期 {a.period}")

    cfg = MinuteConfig(init_cash=a.init_cash, max_hold_days=a.max_hold,
                       stop_loss=a.stop_loss, take_profit=a.take_profit)

    # ── 载入所有股票的行情（一次性，供多次 pass 复用）──
    t_load = time.time()
    book: dict[tuple[str, str], tuple[pd.DataFrame, pd.DataFrame]] = {}
    for mkt, sym in pairs:
        raw = con.execute(f"""
            SELECT {COLS} FROM min_kline
            WHERE market=? AND symbol=? AND period=? ORDER BY ts
        """, [mkt, sym, a.period]).fetchdf()
        if len(raw) < 50:
            continue
        qfq = con.execute(f"""
            SELECT {COLS} FROM min_kline_qfq
            WHERE market=? AND symbol=? AND period=? ORDER BY ts
        """, [mkt, sym, a.period]).fetchdf()
        book[(mkt, sym)] = (raw, qfq)
    print(f"载入 {len(book)} 只行情，耗时 {time.time()-t_load:.1f}s")
    con.close()

    # 交易日切分点
    split_date = None
    if 0 < a.split < 1:
        ds = sorted({d for raw, _ in book.values()
                     for d in pd.to_datetime(raw["trade_date"]).dt.date.unique()})
        if len(ds) >= 10:
            k = int(len(ds) * a.split)
            split_date = ds[k]
            print(f"交易日 {len(ds)} 天，切分点 {split_date} "
                  f"（前 {k} 天样本内 / 后 {len(ds) - k} 天样本外）")

    def run_pass(randomize: bool = False, rep: int = 0, tag: str = "") -> tuple[list, int, int]:
        """跑一遍全样本。randomize=True 时把信号换成「同数量、同时段」的随机信号。"""
        rng = np.random.default_rng(a.seed + 1000 * rep)
        results, n_sig, n_sym = [], 0, 0
        t0 = time.time()
        for i, ((mkt, sym), (raw, qfq)) in enumerate(book.items()):
            sig = np.asarray(generate_signals(qfq), dtype=bool)
            k = int(sig.sum())
            if randomize and k:
                # 候选池 = 与真实信号同一尾盘时段（14:30–14:55）的所有 bar
                hm = pd.to_datetime(qfq["ts"]).dt.hour * 60 + pd.to_datetime(qfq["ts"]).dt.minute
                pool = np.flatnonzero(((hm >= 14 * 60 + 30) & (hm <= 14 * 60 + 55)).to_numpy())
                k = min(k, len(pool))
                sig = np.zeros(len(qfq), dtype=bool)
                sig[rng.choice(pool, size=k, replace=False)] = True
            n_sig += int(sig.sum())
            if not sig.any():
                continue
            n_sym += 1
            results.append(backtest_symbol(raw, sig, symbol=sym, market=mkt,
                                           name=names.get(sym), cfg=cfg))
            if (i + 1) % 500 == 0:
                print(f"  ... {tag}{i+1}/{len(book)} ({time.time()-t0:.0f}s)")
        print(f"  {tag}耗时 {time.time()-t0:.1f}s，信号 {n_sig} 次，覆盖 {n_sym} 只")
        return results, n_sig, n_sym

    print()
    results, n_sig, n_sym = run_pass(tag="[策略] ")
    real = summarize(results, a.init_cash)

    def report(title: str, res) -> None:
        m = summarize(res, a.init_cash)
        print(f"\n=== {title} ===")
        for k, v in m.items():
            print(f"  {k}: {v}")

    report("全样本汇总", results)

    if split_date is not None:
        def cut(res):
            out = []
            for r in res:
                t = r["trades"]
                if not len(t):
                    out.append(r)
                    continue
                mask = pd.to_datetime(t["buy_date"]) < pd.Timestamp(split_date)
                sub = t[mask].reset_index(drop=True)
                out.append({**r, "trades": sub})
            return out

        def cut_after(res):
            out = []
            for r in res:
                t = r["trades"]
                if not len(t):
                    out.append(r)
                    continue
                mask = pd.to_datetime(t["buy_date"]) >= pd.Timestamp(split_date)
                out.append({**r, "trades": t[mask].reset_index(drop=True)})
            return out

        report(f"样本内（买点 < {split_date}）", cut(results))
        report(f"样本外（买点 >= {split_date}）", cut_after(results))

    # ── 置换检验：随机信号对照 ──
    if a.random_control > 0:
        print(f"\n=== 置换检验（随机信号 {a.random_control} 次，同一尾盘时段、同样信号数量）"
              f"[{control_label('stock_timing')}] ===")
        rnd = []
        for rep in range(a.random_control):
            res_r, _, _ = run_pass(randomize=True, rep=rep + 1, tag=f"[随机{rep+1}] ")
            m = summarize(res_r, a.init_cash)
            rnd.append(m)
            print(f"  随机{rep+1}: trades={m['trades']}  avg_ret={m['avg_ret']:+.4%}  "
                  f"win_rate={m['win_rate']:.3f}  total_pnl={m['total_pnl']:,.0f}")
        arr = np.array([m["avg_ret"] for m in rnd], dtype=float)
        mu, sd = float(arr.mean()), float(arr.std(ddof=1)) if len(arr) > 1 else 0.0
        print(f"\n  随机组 avg_ret：均值 {mu:+.4%}  标准差 {sd:.4%}  "
              f"区间 [{arr.min():+.4%}, {arr.max():+.4%}]")
        print(f"  真实策略 avg_ret：{real['avg_ret']:+.4%}")
        if sd > 0:
            z = (real["avg_ret"] - mu) / sd
            print(f"  {format_z_line('stock_timing', z, better=None)}"
                  "   （|z| < 2 基本等同于随机，|z| > 3 才算有真信号）")
        better = int((arr < real["avg_ret"]).sum())
        print(f"  随机组中有 {better}/{len(arr)} 次比真实策略更差"
              f"  → 百分位 {better / len(arr):.0%}")
        print("  注：随机组与真实策略承受完全相同的摩擦成本，"
              "因此差值不含大盘涨跌。")
        print(f"  口径：{control_label('stock_timing')} —— 在同一尾盘时段、同样信号"
              "数量下随机重排信号日期，测的是**个股择时**，不是决策口径。")
        print("  " + decision_banner())

    frames = [r["trades"] for r in results if len(r["trades"])]
    if frames:
        t = pd.concat(frames, ignore_index=True)
        print("\n=== 前 10 笔交易 ===")
        cols = [c for c in ["symbol", "market", "buy_date", "buy_price", "sell_date",
                            "sell_price", "shares", "ret", "pnl", "hold_days"]
                if c in t.columns]
        print(t[cols].head(10).to_string(index=False))
        out = ROOT / "backtest" / "_minute_last_trades.csv"
        t.to_csv(out, index=False, encoding="utf-8-sig")
        print(f"\n全部 {len(t)} 笔交易明细已写入 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
