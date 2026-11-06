# -*- coding: utf-8 -*-
"""买入时点检验：现行「次日开盘全额买入」是否吃亏？

背景
----
2026-11-05 复核发现：n≥5 的 6 个批次里，买入日（T+1）超额 **5 批全负**，均值约 -1.2pp，
而 T+2/T+3 会收回一部分。说明不是「选错票」，更像「开盘追进去、当天被砸」。
量比口径之争最多值 0.1~0.3pp，这块是 1.2pp 量级。

本工具只用**日线**（open/high/low/close），不依赖分钟数据（本机没有 minute.duckdb）：

* 基线：次日开盘价全额买入。
* H1 限价：在开盘价下方 x% 挂单，当日 `low` 触及才算成交。
* H2 高开过滤：高开超过 y% 就不买（避免追情绪高点）。

🔴 关键不是「成交那部分赚多少」——限价单漏掉的往往是最强的票。
   所以同时报：成交率、成交票表现、**未成交票的表现**、以及只用了部分仓位的组合收益。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from data.database import get_connection  # noqa: E402

LIMITS = (0.005, 0.01, 0.015)      # 限价挂单深度
GAPS = (0.01, 0.02)                # 高开过滤阈值
HOLD = (0, 2, 4)                   # 持有交易日数（0=买入日当天）


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="买入时点检验（日线模拟限价单）")
    ap.add_argument("--top", type=int, default=30, help="每批取前 N 只（按 score 降序）")
    ap.add_argument("--min-n", type=int, default=5, help="只统计候选数 >= N 的批次")
    a = ap.parse_args(argv)

    con = get_connection()
    try:
        picks = con.execute("""
            SELECT signal_date, symbol, score FROM signal_records
            WHERE source='daily_picks' ORDER BY signal_date, score DESC
        """).fetchdf()
        kl = con.execute("""
            SELECT symbol, trade_date, open, high, low, close
            FROM daily_kline WHERE trade_date >= CAST('2026-10-15' AS DATE)
              AND open>0 AND close>0 AND high>0 AND low>0
        """).fetchdf()
    finally:
        pass

    kl["trade_date"] = pd.to_datetime(kl["trade_date"]).dt.date
    # 🔴 signal_date 也必须转成 date：DuckDB 取回来是 Timestamp，与 date 键比较会静默 miss
    #    （第一次跑就踩了，整个脚本输出「无数据」而不是报错）。
    picks["signal_date"] = pd.to_datetime(picks["signal_date"]).dt.date
    days = sorted(kl["trade_date"].unique())
    by_day = {d: g.set_index("symbol") for d, g in kl.groupby("trade_date")}
    dpos = {d: i for i, d in enumerate(days)}

    rows = []
    for d, g in picks.groupby("signal_date"):
        g = g.head(a.top)
        if len(g) < a.min_n or d not in dpos:
            continue
        e = dpos[d] + 1
        if e >= len(days):
            continue
        ed = days[e]
        pe, pd_ = by_day[ed], by_day[d]
        prev = pd_["close"].reindex(pe.index)
        gap = pe["open"] / prev - 1
        for sym in g["symbol"]:
            if sym not in pe.index:
                continue
            o = float(pe.loc[sym, "open"]); lo = float(pe.loc[sym, "low"])
            gp = float(gap.loc[sym]) if pd.notna(gap.loc[sym]) else 0.0
            rec = {"date": d, "sym": sym, "open": o, "low": lo, "gap": gp}
            for k in HOLD:
                if e + k >= len(days):
                    rec[f"px{k}"] = float("nan")
                    rec[f"mkt{k}"] = float("nan")
                    continue
                xd = days[e + k]
                rec[f"px{k}"] = float(by_day[xd].loc[by_day[xd].index == sym, "close"].iloc[0])
                closes = by_day[xd]["close"].reindex(pe.index)
                rec[f"mkt{k}"] = float((closes / pe["open"] - 1).mean())
            rows.append(rec)

    df = pd.DataFrame(rows)
    if df.empty:
        print("无数据")
        return 0

    def ret(rec, px, k):
        """以 px 为买入价、持有到 T+k 收盘的收益。"""
        return rec[f"px{k}"] / px - 1

    print(f"样本 {len(df)} 只次 / {df['date'].nunique()} 批（每批前 {a.top} 只，仅候选≥{a.min_n}）")
    print(f"平均隔夜跳空 {df['gap'].mean()*100:+.2f}%；开盘→当日最低 {(df['low']/df['open']-1).mean()*100:+.2f}%")

    base = df.copy()
    print("\n=== 基线：开盘全额买入 ===")
    for k in HOLD:
        ex = (base[f"px{k}"] / base["open"] - 1) - base[f"mkt{k}"]
        print(f"  T+{k+1}: 收益 {((base[f'px{k}']/base['open']-1).mean())*100:+.3f}%  "
              f"超额 {ex.mean()*100:+.3f}%")

    print("\n=== H1 限价挂单（开盘下方 x%，low 触及才成交）===")
    print(f"{'x':>6}{'成交率':>8}{'成交票T+1超额':>15}{'未成交票T+1超额':>17}{'组合超额(含空仓)':>17}")
    mkt0 = base["mkt0"].mean()
    for x in LIMITS:
        px = base["open"] * (1 - x)
        fill = base["low"] <= px
        r1 = (base["px0"] / px - 1) - base["mkt0"]
        # 🔴 未成交＝空仓，收益 0；与「全仓买市场」(mkt0) 相比，其超额是 **-mkt0**，
        #    不是 0。上一版按 0 计，等于假装空仓也能拿到市场收益，把结果抬高了。
        port_ret = ((base["px0"] / px - 1) * fill).sum() / len(base)
        port_ex = port_ret - mkt0
        print(f"{x*100:>5.1f}%{fill.mean()*100:>7.0f}%"
              f"{r1[fill].mean()*100:>+15.3f}{r1[~fill].mean()*100 if (~fill).any() else float('nan'):>+17.3f}"
              f"{port_ex*100:>+17.3f}")

    print("\n=== H2 高开过滤（高开 > y% 不买）===")
    print(f"{'y':>6}{'放弃比例':>10}{'买入票T+1超额':>15}{'放弃票T+1超额':>16}{'组合超额(含空仓)':>17}")
    for y in GAPS:
        keep = base["gap"] <= y
        r1 = (base["px0"] / base["open"] - 1) - base["mkt0"]
        port_ret = ((base["px0"] / base["open"] - 1) * keep).sum() / len(base)
        print(f"{y*100:>5.0f}%{(~keep).mean()*100:>9.0f}%"
              f"{r1[keep].mean()*100:>+15.3f}"
              f"{r1[~keep].mean()*100 if (~keep).any() else float('nan'):>+16.3f}"
              f"{(port_ret - mkt0)*100:>+17.3f}")

    print("\n判读要点：")
    print("  * 若「未成交票」超额明显高于「成交票」→ 限价单在漏掉最强的票，慎用；")
    print("  * 若两者接近而成交票更高 → 说明压价买入确实改善了入场，值得试；")
    print("  * 组合超额 = 成交部分的超额 × 成交率，已含空仓机会成本，别只看成交子集。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
