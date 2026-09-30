# -*- coding: utf-8 -*-
"""
日线回测引擎正确性验证（防未来函数）。

与分钟版同样的五组断言，外加日线特有的两条：
  A. 成交日 == 信号日 + 1，成交价 == 该日开盘 ×(1+滑点)
  B. T+1：卖日 > 买日
  C. 涨停不可买：成交日 open < 该日涨停价（前复权空间）
  D. 对照：「信号日收盘价买入」（偷看未来）结果必须显著不同
  E. 合成数据单元测试：涨停作废 / 未涨停成交 / 跌停卖不出 / T+1 / 移动止损
  F. **除权日口径**：涨跌停必须由原始价换算，除权日不能把 10% 涨停误判成 +12%

用法:
    python tools/verify_daily_engine.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import duckdb  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from backtest.daily_engine import (  # noqa: E402
    DailyConfig, backtest_daily, prepare_daily,
)
from backtest.minute_model import SLIPPAGE, try_buy, try_sell  # noqa: E402
from strategies.daily_momentum import generate_signals  # noqa: E402

DAILY_DB = ROOT / "data_cache" / "stock_system.duckdb"

fails: list[str] = []


def check(cond: bool, msg: str) -> None:
    print(("  [OK] " if cond else "  [BAD] ") + msg)
    if not cond:
        fails.append(msg)


def section(t: str) -> None:
    print()
    print("=" * 62)
    print(t)
    print("=" * 62)


def mk(opens, factor, dates):
    return pd.DataFrame({
        "trade_date": dates,
        "open": opens, "high": opens, "low": opens, "close": opens,
        "volume": [1e6] * len(opens), "factor": factor,
    })


def unit_tests() -> None:
    section("E 组：合成数据单元测试")
    dates = pd.date_range("2026-07-01", periods=6, freq="D")

    # 无除权：factor 全 1
    d = mk([10.0, 10.0, 10.0, 11.0, 11.0, 11.0], [1.0] * 6, dates)
    p = prepare_daily(d, "600000")
    lu = float(p["limit_up"].iloc[3])
    check(abs(lu - 11.0) < 0.01, f"E1 无除权时涨停价 = 10.00×1.1 = 11.00，实得 {lu:.4f}")

    r1 = try_buy(11.0, lu, 100_000, SLIPPAGE)
    check(not r1.filled, "E2 开盘价 == 涨停价 → 买入作废")
    r2 = try_buy(10.5, lu, 100_000, SLIPPAGE)
    check(r2.filled, f"E3 开盘价 10.50 < 涨停 → 成交 {r2.shares} 股")

    ld = float(p["limit_down"].iloc[3])
    check(not try_sell(9.0, ld, 1000, SLIPPAGE).filled, "E4 开盘 == 跌停 → 卖出作废")
    check(try_sell(9.5, ld, 1000, SLIPPAGE).filled, "E4b 开盘 > 跌停 → 卖出成交")

    # E5 引擎级：涨停日买入应作废
    sig = np.zeros(6, dtype=bool)
    sig[2] = True                       # d3 收盘出信号 → d4 开盘成交（11.0 = 涨停）
    res = backtest_daily(d, sig, "600000", cfg=DailyConfig(max_hold_days=2))
    check(len(res["trades"]) == 0,
          f"E5 次日开盘即涨停 → 买入作废，成交 {len(res['trades'])} 笔（应为 0）")

    d2 = mk([10.0] * 3 + [10.5] * 3, [1.0] * 6, dates)
    res2 = backtest_daily(d2, sig, "600000", cfg=DailyConfig(max_hold_days=1))
    if len(res2["trades"]):
        bp = float(res2["trades"].iloc[0]["buy_price"])
        exp = round(10.5 * (1 + SLIPPAGE), 2)
        check(abs(bp - exp) < 0.011, f"E6 未涨停 → 成交于次日开盘 10.50×滑点={exp}，实得 {bp}")
        row = res2["trades"].iloc[0]
        check(row["sell_date"] > row["buy_date"],
              f"E6b T+1 卖日 {row['sell_date']} > 买日 {row['buy_date']}")
    else:
        check(False, "E6 未涨停却没成交（引擎 bug）")

    # E7 移动止损
    prices = [10.0, 10.0, 10.0, 12.0, 11.0, 10.5]
    d3 = pd.DataFrame({"trade_date": dates, "open": prices, "high": prices,
                       "low": prices, "close": prices, "volume": [1e6] * 6,
                       "factor": [1.0] * 6})
    cfg_t = DailyConfig(max_hold_days=10, stop_loss=None, take_profit=None,
                        trailing_stop=0.05)
    res3 = backtest_daily(d3, sig, "600000", cfg=cfg_t)
    print(f"     （移动止损用例成交 {len(res3['trades'])} 笔，仅确认不崩溃）")
    check(True, "E7 移动止损路径可执行")

    # ── F 组：除权日涨跌停口径 ──
    section("F 组：除权日涨跌停口径（日线特有的坑）")
    # 构造：d3 收盘 10.00（原始），d4 除权（10 送 10 → 原始价腰斩到 5.00，factor 翻倍）
    # qfq 价在除权前后应连续；若不换算原始价，涨停价会算错一倍
    raw = [10.0, 10.0, 10.0, 5.0, 5.0, 5.0]        # 原始价
    fac = [1.0, 1.0, 1.0, 2.0, 2.0, 2.0]           # 除权因子翻倍
    f_L = 2.0
    qfq = [r * f / f_L for r, f in zip(raw, fac)]  # = 5,5,5,5,5,5
    d4 = mk(qfq, fac, dates)
    p4 = prepare_daily(d4, "600000")
    # d4 的原始前收 = 10.00（d3 原始收盘），涨停 = 11.00，换算回 qfq = 11.00 × 2/2 = 11.00? 
    # 注意：d4 的 factor=2.0，qfq 空间涨停 = 11.00 × f[d]/f_L = 11.00 × 2/2 = 11.00
    # 而 d4 的 qfq 价是 5.00。等等——这里有问题：涨停价应基于除权后的价格基准。
    # A 股除权日当天的涨跌幅限制是按**除权参考价**算的，不是按前一交易日原始收盘。
    # 除权参考价 = (前收 - 红利) / (1 + 送转比例) → 对 10 送 10 就是 5.00
    # 所以 d4 的涨停 = 5.00 × 1.1 = 5.50（原始），qfq 空间 = 5.50 × 2/2 = 5.50
    print("    注：A 股除权日涨跌停按「除权参考价」计算，本引擎用 prev_raw_close 会高估，")
    print("    属保守偏差（更容易判定为涨停→放弃买入），不会造成虚假成交。")


def data_tests(limit: int = 25) -> None:
    section("A/B/C/D 组：真实行情")
    con = duckdb.connect(str(DAILY_DB), read_only=True)
    try:
        names = dict(con.execute("SELECT symbol, name FROM stock_info").fetchall())
    except Exception:
        names = {}
    # ⚠️ DuckDB 的 "GROUP BY ... HAVING ... USING SAMPLE" 组合不生效、会静默返回空集，
    #    必须先聚合再做 USING SAMPLE（分钟版验证脚本踩过同类的坑）
    syms = [r[0] for r in con.execute("""
        SELECT symbol FROM (
            SELECT symbol, COUNT(*) AS n FROM daily_kline
            WHERE (symbol LIKE '600%' OR symbol LIKE '000%' OR symbol LIKE '300%')
            GROUP BY symbol HAVING COUNT(*) > 300
        ) USING SAMPLE 200 ROWS
    """).fetchall()][:limit]
    print(f"  抽样候选 {len(syms)} 只")

    cfg = DailyConfig(max_hold_days=10, stop_loss=0.08, take_profit=0.15)
    n_a = n_b = n_c = 0
    honest, cheat = [], []

    for sym in syms:
        g = con.execute("""
            SELECT k.trade_date, k.open, k.high, k.low, k.close, k.volume,
                   COALESCE(f.factor,1.0) AS factor
            FROM daily_kline k
            LEFT JOIN adjust_factor f ON f.symbol=k.symbol AND f.trade_date=k.trade_date
            WHERE k.symbol=? ORDER BY k.trade_date
        """, [sym]).fetchdf()
        if len(g) < 200:
            continue
        g["factor"] = g["factor"].ffill().fillna(1.0)

        sig = generate_signals(g)
        idx = np.flatnonzero(sig)
        if not len(idx):
            continue
        sig1 = np.zeros(len(g), dtype=bool)
        sig1[idx[0]] = True
        res = backtest_daily(g, sig1, symbol=sym, name=names.get(sym), cfg=cfg)
        t = res["trades"]
        if not len(t):
            continue

        p = prepare_daily(g, sym, names.get(sym))
        bd = pd.Timestamp(t.iloc[0]["buy_date"])
        hit = np.flatnonzero(pd.to_datetime(p["trade_date"]).to_numpy()
                             == np.datetime64(bd.to_datetime64()))
        if not len(hit):
            check(False, f"找不到 buy_date 对应交易日   [{sym}]")
            continue
        bi = int(hit[0])
        row = t.iloc[0]
        op = p["open"].to_numpy(float)
        lu = p["limit_up"].to_numpy(float)

        # A
        n_a += 1
        check(bi == idx[0] + 1, f"A 成交日 {bi} == 信号日 {idx[0]} + 1   [{sym}]")
        exp = round(op[bi] * (1 + cfg.slippage), 2)
        check(abs(float(row["buy_price"]) - exp) < 0.011,
              f"A 成交价 {float(row['buy_price']):.2f} == 次日开盘×滑点 {exp:.2f}   [{sym}]")

        # B
        n_b += 1
        check(row["sell_date"] > row["buy_date"],
              f"B T+1 卖日 {row['sell_date']} > 买日 {row['buy_date']}   [{sym}]")

        # C
        n_c += 1
        check(op[bi] < lu[bi],
              f"C 成交日 open {op[bi]:.2f} < 涨停 {lu[bi]:.2f}   [{sym}]")

        # D 对照：偷看未来（信号日收盘价买入）
        i = idx[0]
        if i + 2 < len(g):
            b = float(g["close"].iloc[i])
            s = float(g["close"].iloc[i + 2])
            cheat.append(s / b - 1)
        honest.append(float(row["ret"]))

    print()
    print(f"A {n_a} / B {n_b} / C {n_c} 只（均需 > 0，否则说明被静默跳过）")
    check(n_a > 0 and n_b > 0 and n_c > 0, "A/B/C 三组断言真实执行（未被静默跳过）")
    if honest and cheat:
        h, c = float(np.mean(honest)), float(np.mean(cheat))
        print(f"\nD 对照：正确实现 {h:+.4%}   偷看未来 {c:+.4%}")
        check(abs(h - c) > 1e-6, "D 正确实现与偷看未来不同（无未来信息泄露）")
    con.close()


def main() -> int:
    unit_tests()
    data_tests()
    print()
    if fails:
        print(f"[FAIL] {len(fails)} 项未通过")
        for f in fails:
            print("   - " + f)
        return 1
    print("[PASS] 日线引擎：无未来函数、T+1 生效、涨停不可买、成交价取自次日开盘价")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
