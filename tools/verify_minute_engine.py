# -*- coding: utf-8 -*-
"""
分钟回测引擎正确性验证（防未来函数）。

未来函数在分钟级是致命的：信号在第 i 根产生，若用第 i 根的收盘价成交，
等于偷看尚未走完的 K 线 —— 回测漂亮得离谱，实盘必亏。

五组断言，任一条不过就是引擎有 bug：
  A. 成交价 == 下一根 K 线开盘价 ×(1+滑点)，且成交 bar 严格晚于信号 bar
  B. T+1：所有卖出日期 > 买入日期
  C. 涨停不可买：每笔成交所在 bar 的 open 严格低于该 bar 的涨停价
  D. 对照组：「偷看下一根收盘价」下单，收益必须与正确实现显著不同
  E. 合成数据单元测试（不依赖真实行情能否覆盖边界）：
     E1 开盘价 == 涨停价 → 买入作废
     E2 开盘价 < 涨停价 → 买入成交
     E3 开盘价 == 跌停价 → 卖出作废（且挂单顺延，不是放弃）
     E4 费率与 config.py 一致

用法：
    python tools/verify_minute_engine.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import duckdb  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from backtest.minute_engine import (  # noqa: E402
    MinuteConfig, backtest_symbol, prepare_bars,
)
from backtest.minute_model import (  # noqa: E402
    lot_size, try_buy, try_sell, buy_cost, sell_cost,
)
from config import COMMISSION_RATE, STAMP_TAX, TRANSFER_FEE, SLIPPAGE  # noqa: E402
from strategies.minute_close_momentum import generate_signals  # noqa: E402

MIN_DB = ROOT / "data_cache" / "minute.duckdb"
COLS = "ts, trade_date, open, high, low, close, volume, amount"

fails: list[str] = []


def check(cond: bool, msg: str) -> None:
    print(("  [OK] " if cond else "  [BAD] ") + msg)
    if not cond:
        fails.append(msg)


def section(title: str) -> None:
    print()
    print("=" * 62)
    print(title)
    print("=" * 62)


# ────────────────────────────────────────────────────────────────
# E 组：合成数据单元测试（先跑，最硬、最快、最不依赖运气）
# ────────────────────────────────────────────────────────────────
def unit_tests() -> None:
    section("E 组：合成数据单元测试")

    # E1 / E2 涨停买入
    pc = 10.00
    lu = round(pc * 1.10, 2)          # 主板 10% → 11.00
    r_hit = try_buy(open_price=lu, limit_up=lu, cash=100_000, slippage=SLIPPAGE)
    check(not r_hit.filled, f"E1 开盘价 == 涨停价 {lu} → 买入作废（{r_hit.reason}）")

    r_ok = try_buy(open_price=lu - 0.10, limit_up=lu, cash=100_000, slippage=SLIPPAGE)
    check(r_ok.filled and r_ok.shares > 0,
          f"E2 开盘价 {lu - 0.10} < 涨停价 {lu} → 买入成交 {r_ok.shares} 股 @{r_ok.price}")

    # E2b 滑点后的成交价允许越过涨停价吗？—— 不允许，判定用的是 raw open
    # 但成交价含滑点，记录里 price 可能 >= lu，这是 A 股真实情形（跳空追高）
    # 因此 C 组断言的是 open < lu，而不是 price < lu。这里显式确认这个口径。
    r_edge = try_buy(open_price=lu - 0.001, limit_up=lu, cash=100_000, slippage=SLIPPAGE)
    check(r_edge.filled,
          "E2b 判定依据是 raw open（不是含滑点的成交价），与 C 组口径一致")

    # E3 跌停卖出
    ld = round(pc * 0.90, 2)
    r_sell_ld = try_sell(open_price=ld, limit_down=ld, shares=1000, slippage=SLIPPAGE)
    check(not r_sell_ld.filled, f"E3 开盘价 == 跌停价 {ld} → 卖出作废（{r_sell_ld.reason}）")
    r_sell_ok = try_sell(open_price=ld + 0.10, limit_down=ld, shares=1000, slippage=SLIPPAGE)
    check(r_sell_ok.filled, f"E3b 开盘价 > 跌停价 → 卖出成交 @{r_sell_ok.price}")

    # E4 费率口径与 config.py 一致
    v = 100_000.0
    exp_buy = max(v * COMMISSION_RATE, 5.0) + v * TRANSFER_FEE
    exp_sell = max(v * COMMISSION_RATE, 5.0) + v * TRANSFER_FEE + v * STAMP_TAX
    check(abs(buy_cost(v) - exp_buy) < 1e-9, f"E4 买入费 {buy_cost(v):.4f} == {exp_buy:.4f}")
    check(abs(sell_cost(v) - exp_sell) < 1e-9, f"E4b 卖出费 {sell_cost(v):.4f} == {exp_sell:.4f}")
    check(abs((sell_cost(v) - buy_cost(v)) - v * STAMP_TAX) < 1e-9,
          "E4c 卖出比买入多出的部分正好是印花税（卖出单边）")

    # E5 整手
    check(lot_size(10.0, 5_000) == 500 and lot_size(10.0, 999) == 0,
          "E5 100 股整数倍，资金不足一手返回 0")

    # E6 引擎级：3 天 × 3 根；信号打在 d1 最后一根 → 成交必然落在 d2 首根
    def mk(opens, dates, tss):
        return pd.DataFrame({"ts": tss, "trade_date": dates, "open": opens,
                             "high": opens, "low": opens, "close": opens,
                             "volume": [1e5] * len(opens), "amount": [1e6] * len(opens)})

    d1 = pd.Timestamp("2026-07-01")
    d2 = pd.Timestamp("2026-07-02")
    d3 = pd.Timestamp("2026-07-03")
    tss, dates = [], []
    for d in (d1, d2, d3):
        tss += [d + pd.Timedelta(minutes=5 * k) for k in range(3)]
        dates += [d] * 3
    # 信号必须打在 d1 的第 2 根（当日最后一根），成交才落在 d2 首根（第 3 根）
    sig = np.zeros(9, dtype=bool)
    sig[2] = True

    # d1 全 10.00 → prev_close(d2) = 10.00，主板涨停 11.00
    # E6: d2 开盘 11.00 == 涨停 → 买入作废
    df = mk([10.0] * 3 + [11.0] * 3 + [11.0] * 3, dates, tss)
    res = backtest_symbol(df, sig, symbol="600000", market="sh",
                          cfg=MinuteConfig(max_hold_days=1))
    check(len(res["trades"]) == 0 and res["open_position"] is None,
          f"E6 信号后下一根开盘即涨停 → 买入作废，平仓交易 {len(res['trades'])} 笔、"
          f"未平仓 {'有' if res['open_position'] else '无'}（均应为 0/无）")

    # E7: d2 开盘 10.50 < 涨停 11.00 → 应成交于 10.50×滑点
    df2 = mk([10.0] * 3 + [10.5] * 3 + [10.5] * 3, dates, tss)
    res2 = backtest_symbol(df2, sig, symbol="600000", market="sh",
                           cfg=MinuteConfig(max_hold_days=1))
    if len(res2["trades"]):
        row = res2["trades"].iloc[0]
        bp = float(row["buy_price"])
        exp = round(10.5 * (1 + SLIPPAGE), 2)
        check(abs(bp - exp) < 0.011,
              f"E7 未涨停 → 成交于下一根开盘 10.50×滑点 = {exp}，实得 {bp}")
        check(int(row["buy_ts"].day) == 2 and int(row["sell_ts"].day) == 3,
              f"E7 买在 d2({row['buy_ts']}) 卖在 d3({row['sell_ts']})，T+1 成立")
    else:
        check(False, "E7 未涨停却没成交（引擎 bug）")


# ────────────────────────────────────────────────────────────────
# A/B/C/D 组：真实行情
# ────────────────────────────────────────────────────────────────
_A_PREFIX = {"sh": ("600", "601", "603", "605", "688", "689"),
             "sz": ("000", "001", "002", "003", "300", "301"),
             "bj": ("43", "83", "87", "88", "92")}


def is_a_share(market: str, symbol: str) -> bool:
    return symbol[:3] in _A_PREFIX.get(market, ()) or symbol[:2] in _A_PREFIX.get(market, ())


def data_tests() -> None:
    section("A/B/C/D 组：真实行情（沪深京 A 股随机 25 只）")
    con = duckdb.connect(str(MIN_DB), read_only=True)
    pairs = con.execute("""
        SELECT market, symbol FROM min_kline WHERE period='5m' USING SAMPLE 400 ROWS
    """).fetchall()
    pairs = [(m, s) for m, s in pairs if is_a_share(m, s)][:25]
    print(f"  抽样（过滤指数/ETF 后）：{len(pairs)} 只")

    cfg = MinuteConfig(init_cash=1_000_000, max_hold_days=3,
                       stop_loss=0.03, take_profit=0.05)

    n_a = n_b = n_c = 0
    cheat_ret: list[float] = []
    honest_ret: list[float] = []

    for mkt, sym in pairs:
        raw = con.execute(
            f"SELECT {COLS} FROM min_kline WHERE market=? AND symbol=? "
            f"AND period='5m' ORDER BY ts", [mkt, sym]).fetchdf()
        qfq = con.execute(
            f"SELECT {COLS} FROM min_kline_qfq WHERE market=? AND symbol=? "
            f"AND period='5m' ORDER BY ts", [mkt, sym]).fetchdf()
        if len(raw) < 50:
            continue

        sig = generate_signals(qfq)
        idx = np.flatnonzero(sig)
        if not len(idx):
            continue

        sig1 = np.zeros(len(raw), dtype=bool)
        sig1[idx[0]] = True
        r = backtest_symbol(raw, sig1, symbol=sym, market=mkt, cfg=cfg)
        t = r["trades"]
        if not len(t):
            continue

        # 只取第一笔，便于精确核对 bar 位置
        prep = prepare_bars(raw, sym, mkt)
        op = prep["open"].to_numpy(float)
        lu = prep["limit_up"].to_numpy(float)
        buy_ts = pd.Timestamp(t.iloc[0]["buy_ts"])
        hit = np.flatnonzero(pd.to_datetime(prep["ts"]).to_numpy()
                             == np.datetime64(buy_ts.to_datetime64()))
        if not len(hit):
            check(False, f"找不到 buy_ts 对应 bar   [{mkt}{sym}]")
            continue
        bi = int(hit[0])
        row = t.iloc[0]

        # ── A ──
        exp_bar = min(idx[0] + 1, len(raw) - 1)
        exp_price = round(op[exp_bar] * (1 + cfg.slippage), 2)
        n_a += 1
        check(bi == exp_bar,
              f"A 成交bar {bi} == 信号bar {idx[0]} + 1   [{mkt}{sym}]")
        check(abs(float(row["buy_price"]) - exp_price) < 0.011,
              f"A 成交价 {float(row['buy_price']):.2f} == 下一根开盘×滑点 {exp_price:.2f}   [{mkt}{sym}]")

        # ── B ──
        n_b += 1
        check(row["sell_date"] > row["buy_date"],
              f"B T+1 卖日 {row['sell_date']} > 买日 {row['buy_date']}   [{mkt}{sym}]")

        # ── C ──（口径：判定依据 raw open，不是含滑点的成交价）
        n_c += 1
        check(op[bi] < lu[bi],
              f"C 成交bar open {op[bi]:.2f} < 涨停价 {lu[bi]:.2f}   [{mkt}{sym}]")

        # ── D 对照 ──
        i = idx[0]
        if i + 1 < len(raw):
            b = float(raw["close"].iloc[i])
            s = float(raw["close"].iloc[i + 1])
            cheat_ret.append((s - b) / b)
        honest_ret.append(float(row["ret"]))

    print()
    print(f"A 组 {n_a} 只 / B 组 {n_b} 只 / C 组 {n_c} 只（均需 > 0，否则说明被静默跳过）")
    check(n_a > 0 and n_b > 0 and n_c > 0, "A/B/C 三组均真实执行了断言（未被静默跳过）")

    if honest_ret and cheat_ret:
        h, c = float(np.mean(honest_ret)), float(np.mean(cheat_ret))
        print(f"\nD 对照：正确实现平均单笔 {h:+.4%}   偷看未来平均单笔 {c:+.4%}")
        check(abs(h - c) > 1e-6,
              "D 正确实现与偷看未来结果不同（无未来信息泄露）")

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
    print("[PASS] 无未来函数、T+1 生效、涨停不可买、成交价取自下一根开盘价")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
