# -*- coding: utf-8 -*-
"""每日候选清单（P1）。

口径与组合回测**完全同源**：``load_book → build_panel(PRESETS['allowup'], SCORERS['composite'])``，
取**最新交易日**触发信号的股票，再叠加三条**已验证**的过滤器，按综合分排序输出。

过滤器（可用开关关闭，默认全开）：
  * 名称含 ST / 退                → 剔除（不适合作战标的）
  * 20 日均成交额 < 1 亿           → 剔除（单笔 100~250 万的容量要求）
  * 量比（volume/MA20）分位 > 80%  → 剔除（6 年 IC -0.033，量比越高越差）
  * 近 30 自然日上过龙虎榜         → 剔除（上榜后 5 日超额 -1.37%、20 日 -3.80%）

用法：
    python -m tools.daily_picks                 # 默认 10 只
    python -m tools.daily_picks --top 20 --no-lhb
    python -m tools.daily_picks --date 2026-10-16 --csv out.csv
"""
from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta

import numpy as np
import pandas as pd

from data.database import get_connection
from backtest.daily_data import load_book, load_names
from strategies.daily_pullback import PRESETS
from tools.portfolio_backtest import SCORERS, build_panel

MIN_AMOUNT = 1e8        # 20 日均成交额下限（元）
VR_MAX_PCT = 0.80       # 量比分位上限
LHB_DAYS = 30           # 龙虎榜回看窗口（自然日）


def _vr_percentile(panel: dict, target: dict) -> dict:
    """当日截面：每只股的量比分位（0~1）。target = {sym: 行号}"""
    vals = {}
    for sym, j in target.items():
        p = panel[sym]
        v = p["volume"]
        if j < 20:
            continue
        ma = float(np.mean(v[j - 20:j]))          # 前 20 日均量（不含当日，避免自我稀释）
        if ma <= 0:
            continue
        vals[sym] = float(v[j] / ma)
    if not vals:
        return {}
    s = pd.Series(vals)
    return (s.rank(pct=True)).to_dict()


def _lhb_recent(con, day: date, days: int) -> set:
    lo = day - timedelta(days=days)
    rows = con.execute(
        "SELECT DISTINCT symbol FROM lhb_daily WHERE trade_date BETWEEN ? AND ?",
        [lo, day]).fetchall()
    return {r[0] for r in rows}


def _industry_map(con, day: date) -> dict:
    rows = con.execute("""
        WITH lastv AS (
          SELECT symbol, industry_name,
                 ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY start_date DESC) rn
          FROM industry_class_pit WHERE start_date <= CAST(? AS DATE)
        )
        SELECT symbol, industry_name FROM lastv WHERE rn = 1
    """, [day]).fetchall()
    return {r[0]: r[1] for r in rows}


def build_list(top: int = 10, use_lhb: bool = True, use_vr: bool = True,
               min_amount: float = MIN_AMOUNT, asof: date | None = None,
               verbose: bool = True) -> pd.DataFrame:
    con = get_connection()
    names = load_names(con)
    book = load_book(con, min_avg_amount=0, exclude_st=True, names=names, verbose=verbose)
    params = PRESETS["allowup"]
    panel = build_panel(book, params, SCORERS["composite"])

    all_dates = sorted({d for p in panel.values() for d in p["dates"]})
    last = np.datetime64(asof) if asof else all_dates[-1]
    last = np.datetime64(last, "ns")
    last_date = pd.Timestamp(last).date()

    # 当日触发信号的股票
    target = {}
    for sym, p in panel.items():
        idx = p["pos"].get(last)
        if idx is None:
            continue
        if not bool(p["sig"][idx]):
            continue
        if not np.isfinite(p["score"][idx]):
            continue
        target[sym] = idx
    if verbose:
        print(f"\n[date] {last_date}  触发信号 {len(target)} 只")

    vr_pct = _vr_percentile(panel, target) if use_vr else {}
    lhb = _lhb_recent(con, last_date, LHB_DAYS) if use_lhb else set()
    ind = _industry_map(con, last_date)
    con.close()

    rows = []
    for sym, j in target.items():
        p = panel[sym]
        c, v = p["close"], p["volume"]
        if j < 21:
            continue
        amt20 = float(np.mean(v[j - 20:j + 1] * c[j - 20:j + 1]))
        ret20 = float(c[j] / c[j - 20] - 1)
        ma20 = float(np.mean(c[j - 20:j + 1]))
        rets = np.diff(c[j - 20:j + 1]) / c[j - 20:j]
        rows.append({
            "code": sym,
            "name": names.get(sym, ""),
            "industry": ind.get(sym, ""),
            "close": float(c[j]),
            "ret20": ret20,
            "dist_ma20": float(c[j] / ma20 - 1) if ma20 else np.nan,
            "vr_pct": vr_pct.get(sym, np.nan),
            "vol20": float(np.std(rets, ddof=1)) if len(rets) > 1 else np.nan,
            "amt20": amt20,
            "lhb": sym in lhb,
            "score": float(p["score"][j]),
        })
    df = pd.DataFrame(rows)
    if df.empty:
        return df

    # 漏斗（便于看每层剔掉多少）
    n0 = len(df)
    df = df[~df["name"].str.upper().str.contains("ST", na=False)]
    df = df[~df["name"].str.contains("退", na=False)]
    n1 = len(df)
    df = df[df["amt20"] >= min_amount]
    n2 = len(df)
    if use_vr:
        df = df[df["vr_pct"].notna() & (df["vr_pct"] <= VR_MAX_PCT)]
    n3 = len(df)
    if use_lhb:
        df = df[~df["lhb"]]
    n4 = len(df)
    if verbose:
        print(f"[funnel] 信号 {n0} → 去ST {n1} → 成交额≥{min_amount/1e8:.1f}亿 {n2}"
              f" → 量比分位≤{VR_MAX_PCT:.0%} {n3} → 去龙虎榜 {n4}")

    return df.sort_values("score", ascending=False).head(top).reset_index(drop=True)


def _fmt(df: pd.DataFrame) -> str:
    d = df.copy()
    d["ret20"] = (d["ret20"] * 100).round(1).astype(str) + "%"
    d["dist_ma20"] = (d["dist_ma20"] * 100).round(1).astype(str) + "%"
    d["vr_pct"] = (d["vr_pct"] * 100).round(0).astype("Int64").astype(str) + "%"
    d["vol20"] = (d["vol20"] * 100).round(1).astype(str) + "%"
    d["amt20"] = (d["amt20"] / 1e8).round(2)
    d["lhb"] = np.where(d["lhb"], "是", "")
    d["score"] = d["score"].round(2)
    d["close"] = d["close"].round(2)
    d.columns = ["代码", "名称", "行业", "收盘", "20日涨幅", "距MA20",
                 "量比分位", "20日波动", "日均成交额(亿)", "龙虎榜30日", "综合分"]
    return d.to_string(index=False)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="每日候选清单")
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--no-lhb", action="store_true", help="不剔除龙虎榜股")
    ap.add_argument("--no-vr", action="store_true", help="不剔除高量比")
    ap.add_argument("--min-amount", type=float, default=MIN_AMOUNT)
    ap.add_argument("--date", default="", help="指定日期 YYYY-MM-DD（默认最新）")
    ap.add_argument("--csv", default="", help="导出 CSV 路径")
    a = ap.parse_args(argv)

    asof = date.fromisoformat(a.date) if a.date else None
    df = build_list(top=a.top, use_lhb=not a.no_lhb, use_vr=not a.no_vr,
                    min_amount=a.min_amount, asof=asof)
    if df.empty:
        print("当日无符合条件的候选")
        return 0
    print()
    print(_fmt(df))
    if a.csv:
        df.to_csv(a.csv, index=False, encoding="utf-8-sig")
        print(f"\nCSV → {a.csv}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
