# -*- coding: utf-8 -*-
"""
成交时点分布核查 —— 解决「面板诊断说负、置换检验说正」的矛盾（各自口径不同）。

口径（关键，别混用）：
  - 面板诊断（tools/diag_signal_edge.py）= 信号股相对全样本基准的**超额**，
    非置换对照（无随机股票池），**不构成**「选股 alpha」。
  - 置换检验（tools/run_minute_backtest.py:122-128，随机池 = 该股自身尾盘 bar）
    = **个股择时 | stock_timing** 口径，测「该股回踩日买 vs 该股随机日买」，
    **不是**「选此股 vs 随机股」的选股 alpha（唯一决策口径是 universe，
    见 analysis/significance.py::CONTROL_MODES）。

关键疑问：策略信号窗是 14:30–14:55，信号在 14:30 触发时，
成交发生在**当日 14:35 的开盘价**，而不是次日开盘。
面板诊断测的是「次日开盘买入」，两者根本不是一回事。

本脚本直接统计真实成交发生在几点，以及成交 bar 与信号 bar 是否同一天。

用法:
    python tools/check_fill_time.py --limit 60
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

from backtest.minute_engine import MinuteConfig, backtest_symbol, prepare_bars  # noqa: E402
from backtest.universe import load_names, load_universe  # noqa: E402
from strategies.minute_close_momentum import generate_signals  # noqa: E402

MIN_DB = ROOT / "data_cache" / "minute.duckdb"
DAILY_DB = ROOT / "data_cache" / "stock_system.duckdb"
COLS = "ts, trade_date, open, high, low, close, volume, amount"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=60)
    ap.add_argument("--period", default="5m")
    a = ap.parse_args()

    con = duckdb.connect(str(MIN_DB), read_only=True)
    names = load_names(DAILY_DB)
    pairs = load_universe(con, period=a.period, min_avg_amount=2e7, names=names)
    rng = np.random.default_rng(42)
    pairs = [pairs[i] for i in sorted(rng.choice(len(pairs), a.limit, replace=False))]

    cfg = MinuteConfig(init_cash=1_000_000, max_hold_days=3,
                       stop_loss=0.03, take_profit=0.05)

    sig_hm, fill_hm, same_day, gap_bars = [], [], [], []
    for mkt, sym in pairs:
        raw = con.execute(f"""SELECT {COLS} FROM min_kline
                              WHERE market=? AND symbol=? AND period=? ORDER BY ts""",
                          [mkt, sym, a.period]).fetchdf()
        if len(raw) < 50:
            continue
        qfq = con.execute(f"""SELECT {COLS} FROM min_kline_qfq
                              WHERE market=? AND symbol=? AND period=? ORDER BY ts""",
                          [mkt, sym, a.period]).fetchdf()
        sig = np.asarray(generate_signals(qfq), dtype=bool)
        if not sig.any():
            continue
        res = backtest_symbol(raw, sig, symbol=sym, market=mkt,
                              name=names.get(sym), cfg=cfg)
        tr = res["trades"]
        if not len(tr):
            continue
        prep = prepare_bars(raw, sym, mkt)
        pts = pd.to_datetime(prep["ts"])
        idx_of = {t: i for i, t in enumerate(pts)}
        for _, row in tr.iterrows():
            bt = pd.Timestamp(row["buy_ts"])
            bi = idx_of.get(bt)
            if bi is None or bi == 0:
                continue
            # 信号 bar = 成交 bar 的前一根（引擎在第 i+1 根开盘成交）
            s_bar = pts.iloc[bi - 1]
            sig_hm.append(s_bar.hour * 60 + s_bar.minute)
            fill_hm.append(bt.hour * 60 + bt.minute)
            same_day.append(s_bar.date() == bt.date())
            gap_bars.append(1)
    con.close()

    def hm(x):
        return f"{x // 60:02d}:{x % 60:02d}"

    n = len(fill_hm)
    print(f"成交样本 {n} 笔\n")
    print("=== 信号 bar 时刻分布 ===")
    for v, c in pd.Series(sig_hm).value_counts().sort_index().items():
        print(f"  {hm(v)}  {c:>5}  {c / n:6.1%}")
    print("\n=== 成交 bar 时刻分布 ===")
    for v, c in pd.Series(fill_hm).value_counts().sort_index().items():
        print(f"  {hm(v)}  {c:>5}  {c / n:6.1%}")

    sd = int(np.sum(same_day))
    print(f"\n=== 信号与成交是否同一天 ===")
    print(f"  同一天成交（当日尾盘就进场）: {sd:>5}  {sd / n:6.1%}")
    print(f"  跨日成交（次日开盘进场）  : {n - sd:>5}  {(n - sd) / n:6.1%}")

    print("\n=== 判读 ===")
    if sd / n > 0.5:
        print("  → 超过半数的成交发生在【信号当日尾盘】，不是次日开盘。")
        print("    面板诊断测的「次日开盘买入」与策略实际入场方式不符，")
        print("    两者的 alpha 结论本就不可直接比较。")
    else:
        print("  → 多数成交发生在次日开盘，与面板诊断口径一致，矛盾仍需另找原因。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
