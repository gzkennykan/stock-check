# -*- coding: utf-8 -*-
"""A/B 对照：量比分位「池内(pool)」vs「全市场(market)」两种口径的同日表现。

用法
----
    python tools/compare_vr_scope.py                 # 最近 10 个有信号的交易日
    python tools/compare_vr_scope.py --days 3        # 只看最近 3 天
    python tools/compare_vr_scope.py --dates 2026-11-03,2026-11-04

口径与生产一致：**信号日次日开盘买入**，持有到 T+1/T+2/T+3/T+5 收盘，
与全市场等权同窗口收益比较。两种口径只在「量比那一步保留谁」上不同。

为什么单独做工具而不改生产
--------------------------
``build_list`` 的生产默认已于 **2026-11-06** 从 ``pool`` 切到 ``market``；
本工具两个口径都算，结论因此不再依赖「当前默认是哪个」。
它只读：不改 signal_records、不写 data_cache，随时可跑。
"""
from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from data.database import get_connection          # noqa: E402
from backtest.daily_data import load_book, load_names  # noqa: E402
from strategies.daily_pullback import PRESETS      # noqa: E402
from tools.portfolio_backtest import SCORERS, build_panel  # noqa: E402
from tools.daily_picks import build_list          # noqa: E402

HORIZONS = (0, 1, 2, 4)
TOP = 30


def _fwd_returns(days: list, by_day: dict, sig_date: date, symbols):
    """信号日次日开盘买入 → 各 T+N 收盘；返回 {k: (候选收益均值, 市场均值)}。"""
    pos = {d: i for i, d in enumerate(days)}
    if sig_date not in pos:
        return {}
    e = pos[sig_date] + 1
    if e >= len(days):
        return {}
    ed = days[e]
    pe = by_day[ed]
    out = {}
    for k in HORIZONS:
        if e + k >= len(days):
            continue
        xd = days[e + k]
        close = by_day[xd]["close"].reindex(pe.index)
        mkt = float((close / pe["open"] - 1).mean())
        sub = pe[pe.index.isin(symbols)]
        c2 = by_day[xd]["close"].reindex(sub.index)
        ret = float((c2 / sub["open"] - 1).mean()) if len(sub) else float("nan")
        out[k] = (ret, mkt)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="量比分位口径 A/B 对照")
    ap.add_argument("--days", type=int, default=10, help="回看多少个有信号的交易日")
    ap.add_argument("--dates", default="", help="指定日期，逗号分隔 YYYY-MM-DD")
    ap.add_argument("--top", type=int, default=TOP, help=f"取前 N 只（默认 {TOP}）")
    a = ap.parse_args(argv)

    con = get_connection()
    try:
        sig_dates = [r[0] for r in con.execute(
            "SELECT DISTINCT signal_date FROM signal_records "
            "WHERE source='daily_picks' ORDER BY 1 DESC").fetchall()]
        kl = con.execute(
            "SELECT symbol, trade_date, open, close FROM daily_kline "
            "WHERE trade_date >= CAST('2026-09-25' AS DATE) AND open>0 AND close>0"
        ).fetchdf()
        # 🔴 统一成 datetime.date：signal_records 的 signal_date 是 date，若这里是 Timestamp，
        #    字典查找会静默 miss（`sig_date not in pos`），整天对不上。
        kl["trade_date"] = pd.to_datetime(kl["trade_date"]).dt.date
        names = load_names(con)
        book = load_book(con, min_avg_amount=0, exclude_st=True, names=names, verbose=False)
        panel = build_panel(book, PRESETS["allowup"], SCORERS["composite"])
    finally:
        con.close()

    if a.dates:
        want = [date.fromisoformat(x.strip()) for x in a.dates.split(",") if x.strip()]
        sig_dates = [d for d in want if d in set(sig_dates)]
    else:
        sig_dates = sorted(sig_dates, reverse=True)[: a.days]
    sig_dates = sorted(sig_dates)

    ctx = {"con": None, "names": names, "panel": panel}
    # 用项目单例，不另开只读连接：同进程已有 read-write 连接时，再开 read_only
    # 会撞 DuckDB 的 "different configuration"（2026-10-27 界面那个坑的同款）。
    ctx["con"] = get_connection()

    days = sorted(kl["trade_date"].unique())
    by_day = {d: g.set_index("symbol") for d, g in kl.groupby("trade_date")}
    rows = []
    try:
        for d in sig_dates:
            res = {}
            for scope in ("pool", "market"):
                df = build_list(top=a.top, asof=d, verbose=False, min_picks=0,
                                vr_scope=scope, ctx=ctx)
                res[scope] = df
            n_pool, n_mkt = len(res["pool"]), len(res["market"])
            sym_pool = set(res["pool"]["code"]) if not res["pool"].empty else set()
            sym_mkt = set(res["market"]["code"]) if not res["market"].empty else set()
            rp = _fwd_returns(days, by_day, d, sym_pool)
            rm = _fwd_returns(days, by_day, d, sym_mkt)
            rec = {"date": d, "n_pool": n_pool, "n_mkt": n_mkt,
                   "overlap": len(sym_pool & sym_mkt)}
            for k in HORIZONS:
                rec[f"pool_{k}"] = (rp[k][0] - rp[k][1]) if k in rp else float("nan")
                rec[f"mkt_{k}"] = (rm[k][0] - rm[k][1]) if k in rm else float("nan")
            rows.append(rec)
    finally:
        pass        # 单例连接不在此关闭（close 是 no-op，且后续调用可能还要用）

    df = pd.DataFrame(rows)
    print(f"A/B 对照（top={a.top}，超额＝候选等权 − 全市场等权，单位 %）")
    print(f"{'信号日':<12}{'pool只数':>9}{'market只数':>11}{'重叠':>6}"
          + "".join(f"{'pool T+'+str(k+1):>12}" for k in HORIZONS)
          + "".join(f"{'mkt T+'+str(k+1):>12}" for k in HORIZONS))
    for _, r in df.iterrows():
        line = f"{str(r['date'])[:10]:<12}{int(r['n_pool']):>9}{int(r['n_mkt']):>11}{int(r['overlap']):>6}"
        line += "".join(f"{r[f'pool_{k}']*100:>+12.2f}" for k in HORIZONS)
        line += "".join(f"{r[f'mkt_{k}']*100:>+12.2f}" for k in HORIZONS)
        print(line)

    print("\n=== 汇总（按批次等权；括号内为该口径相对另一口径的差值）===")
    print(f"{'窗口':<6}{'pool 均值%':>12}{'market 均值%':>14}{'差值':>9}{'pool胜率%':>11}{'market胜率%':>12}")
    for k in HORIZONS:
        p = df[f"pool_{k}"].dropna()
        m = df[f"mkt_{k}"].dropna()
        if p.empty or m.empty:
            continue
        diff = m.mean() - p.mean()
        print(f"{'T+'+str(k+1):<6}{p.mean()*100:>12.3f}{m.mean()*100:>14.3f}"
              f"{diff*100:>+9.3f}{(p>0).mean()*100:>11.0f}{(m>0).mean()*100:>12.0f}")

    print(f"\n样本批次 {len(df)}；口径差异只影响「量比分位」这一步保留谁。")

    # 🔴 分层汇总：n<5 的批次等权其实是「单票/双票」，一个 +4% 的异常值就能把均值翻正
    #    （实测 11-02 只有 1 只、+4.44%，直接把全样本 T+1 从负拉成正）。
    #    决策要看这一块，而不是上面那块。
    sub = df[df["n_pool"] >= 5]
    print(f"\n=== 汇总（仅候选数 ≥5 的批次，共 {len(sub)} 批 —— 决策看这块）===")
    if sub.empty:
        print("  无可比批次：所有批次的候选数都 < 5，样本不足以判断")
    else:
        print(f"{'窗口':<6}{'pool 均值%':>12}{'market 均值%':>14}{'差值':>9}"
              f"{'pool中位%':>11}{'mkt中位%':>10}")
        for k in HORIZONS:
            p = sub[f"pool_{k}"].dropna()
            m = sub[f"mkt_{k}"].dropna()
            if p.empty or m.empty:
                continue
            print(f"{'T+'+str(k+1):<6}{p.mean()*100:>12.3f}{m.mean()*100:>14.3f}"
                  f"{(m.mean()-p.mean())*100:>+9.3f}"
                  f"{p.median()*100:>11.3f}{m.median()*100:>10.3f}")

    print("\n判据建议：至少 3 个交易日、且同一窗口上 market 均值不差于 pool，才考虑切默认。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
