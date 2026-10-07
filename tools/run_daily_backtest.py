# -*- coding: utf-8 -*-
"""
日线回测跑批入口（方案 1：拉长持仓周期摊薄摩擦）。

与分钟版相同的验证纪律
----------------------
1. 标的池过滤（A 股个股、剔 ST、日均成交额门槛）
2. **样本内 / 样本外按日期切分**（默认 2025-01-01：内 2021~2024，外 2025 至今）
3. **置换检验**：随机信号对照，同样的信号数量、同样的日期范围

用法:
    python tools/run_daily_backtest.py --limit 300
    python tools/run_daily_backtest.py --limit 0 --random-control 3
    python tools/run_daily_backtest.py --max-hold 10 --stop-loss 0.08 --take-profit 0.15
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
from backtest.daily_data import load_book, load_names  # noqa: E402
from backtest.daily_engine import DailyConfig, backtest_daily, summarize  # noqa: E402
from strategies import daily_momentum, daily_pullback  # noqa: E402
from strategies.daily_momentum import DEFAULT_PARAMS  # noqa: E402

DAILY_DB = ROOT / "data_cache" / "stock_system.duckdb"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=300, help="0=全部")
    ap.add_argument("--min-amount", type=float, default=2e7)
    ap.add_argument("--max-hold", type=int, default=10)
    ap.add_argument("--stop-loss", type=float, default=0.08)
    ap.add_argument("--take-profit", type=float, default=0.15)
    ap.add_argument("--trailing", type=float, default=0.0, help="移动止损，0=不启用")
    ap.add_argument("--no-exit", action="store_true",
                    help="不设止损止盈，只按最长持有天数卖出（扫描里最优组合常是这种）")
    ap.add_argument("--strategy", default="pullback", choices=["pullback", "momentum"],
                    help="pullback=大涨后缩量回踩（已通过置换检验）；momentum=放量上涨（已证伪）")
    ap.add_argument("--preset", default="", help="pullback 的参数预设，见 daily_pullback.PRESETS")
    ap.add_argument("--init-cash", type=float, default=1_000_000)
    ap.add_argument("--split-date", default="2025-01-01")
    ap.add_argument("--random-control", type=int, default=0)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--include-st", action="store_true")
    # 信号参数
    ap.add_argument("--min-gain", type=float, default=DEFAULT_PARAMS["min_gain"])
    ap.add_argument("--max-gain", type=float, default=DEFAULT_PARAMS["max_gain"])
    ap.add_argument("--vol-mult", type=float, default=DEFAULT_PARAMS["vol_mult"])
    ap.add_argument("--above-ma", action="store_true")
    a = ap.parse_args()

    if a.strategy == "pullback":
        params = dict(daily_pullback.PRESETS.get(a.preset, daily_pullback.PRESETS["allowup"]))
        # 命令行仍可单独覆盖前日涨幅阈值与量能上限
        if a.min_gain != DEFAULT_PARAMS["min_gain"]:
            params["prev_min"] = a.min_gain
        if a.vol_mult <= 1.0:
            params["vol_max"] = a.vol_mult
        gen = daily_pullback.generate_signals
    else:
        params = {"min_gain": a.min_gain, "max_gain": a.max_gain,
                  "vol_mult": a.vol_mult, "require_above_ma": a.above_ma}
        gen = daily_momentum.generate_signals
    sl = None if (a.no_exit or a.stop_loss <= 0) else a.stop_loss
    tp = None if (a.no_exit or a.take_profit <= 0) else a.take_profit
    print(f"策略: {a.strategy}  参数: {params}")
    print(f"持仓: <={a.max_hold}日 止损{sl} 止盈{tp}")

    con = duckdb.connect(str(DAILY_DB), read_only=True)
    names = load_names(con)
    book = load_book(con, a.min_amount, not a.include_st, names)
    con.close()

    if a.limit > 0 and len(book) > a.limit:
        rng = np.random.default_rng(a.seed)
        keys = sorted(book)
        book = {k: book[k] for k in [keys[i] for i in sorted(rng.choice(len(keys), a.limit, replace=False))]}
    print(f"实跑 {len(book)} 只，切分点 {a.split_date}\n")

    sl = None if (a.no_exit or a.stop_loss <= 0) else a.stop_loss
    tp = None if (a.no_exit or a.take_profit <= 0) else a.take_profit
    cfg = DailyConfig(init_cash=a.init_cash, max_hold_days=a.max_hold,
                      stop_loss=sl, take_profit=tp,
                      trailing_stop=(a.trailing or None))

    split = pd.Timestamp(a.split_date)

    def run(randomize: bool = False, rep: int = 0, tag: str = "") -> list:
        rng = np.random.default_rng(a.seed + 1000 * rep)
        res, n_sig, t0 = [], 0, time.time()
        for i, (sym, g) in enumerate(book.items()):
            sig = gen(g, params)
            k = int(sig.sum())
            if randomize and k:
                pool = np.flatnonzero(np.arange(len(g)) >= 60)   # 留出均量窗口
                k = min(k, len(pool))
                sig = np.zeros(len(g), dtype=bool)
                sig[rng.choice(pool, size=k, replace=False)] = True
            n_sig += int(sig.sum())
            if not sig.any():
                continue
            res.append(backtest_daily(g, sig, symbol=sym, name=names.get(sym), cfg=cfg))
            if (i + 1) % 800 == 0:
                print(f"  ... {tag}{i+1}/{len(book)} ({time.time()-t0:.0f}s)")
        print(f"  {tag}耗时 {time.time()-t0:.0f}s，信号 {n_sig} 次")
        return res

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

    results = run(tag="[策略] ")
    print()
    for nm, sub in (("全样本", results),
                    (f"样本内 <{a.split_date}", cut(results, False)),
                    (f"样本外 >={a.split_date}", cut(results, True))):
        m = summarize(sub, a.init_cash)
        print(f"=== {nm} ===")
        print(f"  {m}\n")
    real = summarize(results, a.init_cash)

    if a.random_control > 0:
        print(f"=== 置换检验（随机信号 {a.random_control} 次）"
              f"[{control_label('stock_timing')}] ===")
        rnd = []
        for rep in range(a.random_control):
            rr = run(randomize=True, rep=rep + 1, tag=f"[随机{rep+1}] ")
            m = summarize(rr, a.init_cash)
            rnd.append(m)
            print(f"  随机{rep+1}: {m['trades']} 笔  单笔净 {m['net_per_trade']:+.4%}  "
                  f"胜率 {m['win_rate']:.3f}")
        arr = np.array([m["net_per_trade"] for m in rnd], dtype=float)
        mu, sd = float(arr.mean()), float(arr.std(ddof=1)) if len(arr) > 1 else 0.0
        print(f"\n  随机组 单笔净 {mu:+.4%} ± {sd:.4%}")
        print(f"  真实   单笔净 {real['net_per_trade']:+.4%}")
        if sd > 0:
            print("  " + format_z_line(
                "stock_timing", (real["net_per_trade"] - mu) / sd))
        better = int((arr < real["net_per_trade"]).sum())
        print(f"  百分位 {better}/{len(arr)}")
        print("  口径：本对照打乱**该股自己的**信号日期，测个股择时，不是决策口径。")
        print("  " + decision_banner())

    frames = [r["trades"] for r in results if len(r["trades"])]
    if frames:
        t = pd.concat(frames, ignore_index=True)
        out = ROOT / "backtest" / "_daily_last_trades.csv"
        t.to_csv(out, index=False, encoding="utf-8-sig")
        print(f"\n{len(t)} 笔交易明细 → {out}")

        # ── 实操可行性：收益分布 + 每日信号量 ──
        print("\n=== 收益分布（单笔收益率）===")
        for q in (0.05, 0.25, 0.50, 0.75, 0.95):
            print(f"  {q:>4.0%} 分位 {t['ret'].quantile(q):+8.3%}")
        print(f"  均值 {t['ret'].mean():+.3%}   最大 {t['ret'].max():+.3%}   "
              f"最小 {t['ret'].min():+.3%}")
        print(f"  盈利笔占比 {(t['ret'] > 0).mean():.1%}")

        bd = pd.to_datetime(t["buy_date"])
        per_day = bd.dt.date.value_counts()
        print(f"\n=== 每日买入笔数（容量）===")
        print(f"  中位 {per_day.median():.0f} 笔/日   均值 {per_day.mean():.1f} 笔/日   "
              f"最多 {per_day.max()} 笔/日")
        print(f"  → 手动下单每天只能接几笔，必须做排序截断（下一步）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
