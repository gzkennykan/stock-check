# -*- coding: utf-8 -*-
"""
每日交易计划生成器（批量执行版）。

定位
----
已验证有效的策略是「大涨后缩量回踩」（strategies/daily_pullback.py），
但实测结论是：**alpha 在择时不在选股**，且收益呈彩票型（1.2% 的交易贡献 59% 收益），
必须**同时持有 100~400 只**才吃得饱（20 仓 CAGR +3%/回撤 −39%，
400 仓 CAGR +6.7%/回撤 −9.3%）。

所以本工具不推"几只精选"，而是输出**完整的批量清单**：
  买入清单（信号股 + 建议股数 + 建议金额）
  卖出清单（触发止盈/止损/到期的持仓）
  当前持仓一览

由你过目后决定如何下单 —— 系统不自动下单。

⚠️ 排序没有 alpha 价值（实测 4 种打分与随机无差别）—— 这是 **score_rank** 口径的
   结论（组合层打乱信号股排序、仍买信号股，只测「打分排序有无增量」；
   见 analysis/significance.py::CONTROL_MODES）。
   「选此股 vs 随机股」的选股 alpha 是**真实但极薄**的，唯一决策口径是 **universe**。
   这里的排序**只用于截断**，不代表"排名靠前的更好"。

持仓与成交：唯一权威来源是 DuckDB 的 ``trade_ledger`` 台账表
----------------------------------------------------------
历史实现把持仓写进 ``data_cache/portfolio_state.json``，并用 ``buy_date="NEXT_OPEN"``
标记「次日开盘成交」——该魔法字符串在次日运行时会抛 DateParseError，且计划价被当成
成交价。现已改为**两阶段「挂单 → 结算」**：

  1. ``--commit`` 当天只写 ``status='PENDING'`` 的**挂单**（``plan_date`` = 当天库内
     最新交易日 D，``trade_date`` 为 NULL）；
  2. **下一次运行**时先 ``settle_pending_orders``：对每条 PENDING 取该股日线上
     「第一个 ``trade_date > plan_date`` 且 ``<= as_of`` 的 ``open``」作为真实成交价，
     回写 ``price/trade_date/fee/amount`` → ``status='FILLED'``。

这样日期是真实交易日、价格是真实开盘价，``NEXT_OPEN`` 被结构性消灭，并免费得到
「计划参考价 vs 真实成交价」的实测滑点（本项目核心痛点：成本是 alpha 的 3.8 倍）。

🔴 日链自 2026-11-30 起默认带 ``--commit``（``sync_daily.bat`` 第 (6) 步）
-----------------------------------------------------------------------------
在此之前链路从不提交，台账自 2026-10-08 起再没滚过：09-30 那一批 80 只全部触发止损
却卖不掉，现金 656,818 / 持仓 80 只 / 每仓 3,284 元 全是冻结值，而每天照常打印 ——
「看起来在工作」的静默失真，比直接报错更难发现。
当时做过的判定依据（供复核）：10-08 之后 ``xdxr_event`` 除权事件 **0 次**，
且台账价与「按今日锚点重述的当日 qfq 收盘」只差中位 +1.22%（= 当日开盘 vs 收盘的日内波动），
故那些 -37%~-68% 是**真实亏损**，不是前复权重述造成的假象 ⇒ 没有理由 reset，如实结算。
⚠️ 纸面账户是**比例模拟**（初始 100 万 / 200 仓 ⇒ 每仓约 5 千元），
所以它量出来的滑点结构与「单笔 100~250 万」的实盘差好几个数量级，**不可直接迁移**；
它只负责让持仓/现金不再撒谎。

用法
----
    python tools/gen_daily_orders.py                      # 只读，输出计划
    python tools/gen_daily_orders.py --slots 200          # 指定并发仓位上限（默认 200）
    python tools/gen_daily_orders.py --commit             # 把计划写成 PENDING 挂单台账
    python tools/gen_daily_orders.py --top-n 30           # 限制当日新开笔数
    python tools/gen_daily_orders.py --max-stale-days 5   # 收紧新鲜度阈值（默认 10）
    python tools/gen_daily_orders.py --allow-stale        # 库内数据陈旧也强制出计划
    python tools/gen_daily_orders.py --reset              # 清空纸面台账（慎用）

新鲜度闸门
----------
若库内最新交易日 D 距今天超过 --max-stale-days（默认 10，足够跨春节长假），
脚本会打印 ERROR 并以退出码 2 结束 —— 防止数据停更后仍照常出一份「看着正常」
其实是基于陈年数据的计划。确认要强出可加 --allow-stale（会改打 WARNING）。

时间线（重要）
------------
信号在 D 日**收盘**产生 → 计划在 D 的**下一交易日开盘**执行。
所以应在本交易日收盘后运行，拿到的清单次日开盘用。
"""
from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import duckdb  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from backtest.daily_data import load_book, load_names  # noqa: E402
from backtest.minute_model import buy_cost, lot_size  # noqa: E402
from data.database import (  # noqa: E402
    compute_cash_balance,
    delete_trade_ledger,
    insert_trade_ledger,
    reconstruct_positions,
    settle_pending_orders,
)
from analysis.significance import CANONICAL_ALPHA, DECISION_MODE  # noqa: E402
from data.screener import recent_lhb_symbols  # noqa: E402
from strategies.daily_pullback import PRESETS, compute_features, generate_signals  # noqa: E402
from tools.portfolio_backtest import SCORERS  # noqa: E402

DAILY_DB = ROOT / "data_cache" / "stock_system.duckdb"
OUT_DIR = ROOT / "backtest"

DEFAULT_SLOTS = 200
DEFAULT_MAX_HOLD = 20
DEFAULT_STOP = 0.10
DEFAULT_TP = 0.20
SLIPPAGE = 0.001
MODE = "paper"          # 台账模式：纸面

# 实测（全库 1251 个交易日 / 1229 个有信号日，preset=allowup；截至 2026-09-28，
# 当前库已增至 1254 个交易日）：
# 每日信号数 中位 38 / 均值 74.6 / P10 8 / P90 169 —— 波动极大，
# 少的时候只有个位数。用于估算稳态持仓，别当作每天都有这么多。
SIGNALS_PER_DAY = {"median": 38, "mean": 74.6, "p10": 8, "p90": 169}


def ranking_disclaimer() -> str:
    """买入清单排序提示。

    口径加固（2026-10-07）：旧文案断言「选股没有 alpha」（该论断是错的）——它是把
    **score_rank** 对照误读成 **universe** 结论（见 ``analysis/significance.py``）——
    score_rank 仍买信号股，只能测打分排序；真正测「信号股 vs 随机股」的是 universe。
    排序确实只用于截断，但选股 alpha 是**真实而极薄**的，不可说成「无」。
    数字一律取自 ``CANONICAL_ALPHA``，不硬编码。
    """
    a = CANONICAL_ALPHA
    return (
        "⚠️ 排序仅用于截断，不代表优先级 —— 信号选股 alpha 真实但极薄"
        f"（{a['per_trade'] * 100:+.4f}%/笔，{DECISION_MODE} 对照 z={a['z']:+.2f}），"
        f"且单次来回成本 {a['round_trip_cost'] * 100:.3f}% 是其 {a['cost_multiple']} 倍；"
        "清单内任意子集效果相当。\n"
        "   🔴 口径注（2026-10-19）：上面 0.312% 是**全额口径**，其中 0.2pp 是滑点，"
        "而滑点**已扣在成交价（ret）里**，不能重复扣；按万1 佣金实际应扣**规费 0.072%**，"
        "倍数约 **1.08×**（基本打平）。详见 docs/cost_structure_2026-10-19.md。"
    )


def _next_ledger_id(seq_counter: dict, side: str, plan_date: str, symbol: str) -> str:
    """生成自然键 ledger_id：``f"{side}-{plan_date}-{symbol}-{seq}"``。

    同一 (side, symbol) 在同一天重复下单时 ``seq`` 递增；不同天 / 不同股 / 不同方向
    天然区分，重复导入天然幂等（同一 id upsert）。
    """
    key = (side, plan_date, symbol)
    seq = seq_counter.get(key, 0)
    seq_counter[key] = seq + 1
    return f"{side}-{plan_date}-{symbol}-{seq}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--slots", type=int, default=0,
                    help=f"并发仓位上限，0=用默认（{DEFAULT_SLOTS}）")
    ap.add_argument("--top-n", type=int, default=0, help="当日最多新开笔数，0=不限制（填满空位）")
    ap.add_argument("--max-hold", type=int, default=DEFAULT_MAX_HOLD)
    ap.add_argument("--stop-loss", type=float, default=DEFAULT_STOP)
    ap.add_argument("--take-profit", type=float, default=DEFAULT_TP)
    ap.add_argument("--preset", default="allowup", choices=list(PRESETS))
    ap.add_argument("--score", default="composite", choices=list(SCORERS))
    ap.add_argument("--init-cash", type=float, default=0, help="初始化资金，0=100万")
    ap.add_argument("--per-slot", type=float, default=0,
                    help="每仓目标金额（元），0=按 总权益/仓位上限 均分")
    ap.add_argument("--min-amount", type=float, default=2e7)
    ap.add_argument("--keep-lhb", action="store_true",
                    help="保留近 N 日上过龙虎榜的股票（**默认剔除**）。"
                         "依据：上榜后 5 日超额 -1.37%%、20 日 -3.80%%（docs/lhb_event_2026-10-19.md）")
    ap.add_argument("--lhb-days", type=int, default=30, help="龙虎榜回看窗口（自然日，默认 30）")
    ap.add_argument("--max-stale-days", type=int, default=10,
                    help="库内最新交易日距今超过该天数即拒绝出计划（默认 10，足够跨春节长假）")
    ap.add_argument("--allow-stale", action="store_true",
                    help="忽略新鲜度闸门：库内数据陈旧也强制出计划（改打 WARNING）")
    ap.add_argument("--commit", action="store_true",
                    help="把计划写成 PENDING 挂单台账（次日开盘结算为真实成交）")
    ap.add_argument("--reset", action="store_true", help="清空纸面台账（慎用）")
    a = ap.parse_args()

    con = duckdb.connect(str(DAILY_DB), read_only=True)
    names = load_names(con)
    book = load_book(con, a.min_amount, True, names)
    con.close()
    print()

    params = dict(PRESETS[a.preset])
    scorer = SCORERS[a.score]

    # ── 最新交易日 D 与交易日历 ──
    all_dates = np.array(sorted({d for g in book.values()
                                 for d in pd.to_datetime(g["trade_date"]).to_numpy()}),
                         dtype="datetime64[ns]")
    D = all_dates[-1]
    d_str = str(pd.Timestamp(D).date())
    print(f"库内最新交易日 D = {d_str}（全库 {len(all_dates)} 个交易日）")
    print(f"→ 信号基于 {d_str} 收盘，计划在【下一交易日开盘】执行\n")
    # 🔴 口径声明必须打印出来：本工具与 daily_picks 同一天会给出相差数倍的候选数
    #    （2026-11-30：本工具 73 只 / daily_picks 18 只），差异几乎全部来自成交额门槛
    #    （本工具 2,000 万 对 daily_picks 1 亿）。两者**不是同一份清单的两种排序**，
    #    而是两个不同的产品：这里求「与回测 universe 同源的批量建仓池」，
    #    那里求「可人工下单的少数精选」。不写清楚就会被当成其中一个算错了。
    print("[口径] 回测同源 universe：load_book 60日额≥2,000万 + "
          "daily_pullback(allowup) + composite\n"
          "       无 1 亿容量门槛、无量比分位过滤 ⇒ 这是**批量建仓池**，不是精选清单。\n"
          "       对照：python -m tools.daily_picks（额外叠 1 亿 + 量比分位≤80%）。")

    # ── 新鲜度闸门：库内最新交易日距今过久即拒绝出计划 ──
    # 否则数据停更（同步链路静默失败）时，本脚本仍会照常输出一份「看着正常」
    # 实则基于陈年数据的计划 —— 这正是要治理的每日链路静默失败的一环。
    gap = (date.today() - pd.Timestamp(D).date()).days
    if gap > a.max_stale_days:
        if a.allow_stale:
            print(f"WARNING: 库内最新交易日 {d_str} 距今 {gap} 天，"
                  f"超过阈值 {a.max_stale_days} 天，但已加 --allow-stale，继续。\n")
        else:
            print(f"ERROR: 库内最新交易日 {d_str} 距今 {gap} 天，"
                  f"超过阈值 {a.max_stale_days} 天 —— 数据疑似停更，拒绝出计划。")
            print("       请先运行每日同步（sync_daily.bat）；"
                  "确认要强出可加 --allow-stale。")
            return 2

    # ── ⓪ 结算上一批 PENDING 挂单（挂单 → 真实成交）──
    report = settle_pending_orders(as_of=d_str, mode=MODE)
    if report.empty:
        n_settled = n_still = 0
    else:
        n_settled = int((report["result"] == "settled").sum())
        n_still = int((report["result"] == "still_pending").sum())
    print(f"[结算] 结算 {n_settled} 笔 / 仍挂 {n_still} 笔")

    # ── reset：清空纸面台账 ──
    if a.reset:
        deleted = delete_trade_ledger(mode=MODE)
        print(f"[reset] 已清空纸面台账 {deleted} 行")

    # ── 状态（台账即唯一权威来源）──
    slots = a.slots if a.slots and a.slots > 0 else DEFAULT_SLOTS
    positions = reconstruct_positions(mode=MODE)
    cash = compute_cash_balance(a.init_cash or 1_000_000.0, mode=MODE)
    print(f"当前状态：现金 {cash:,.0f}   持仓 {len(positions)} 只   "
          f"仓位上限 {slots}")

    # ── ① 卖出清单 ──
    sell_rows = []
    keep = []
    for p in positions.to_dict("records"):
        sym = str(p["symbol"])
        g = book.get(sym)
        if g is None:
            sell_rows.append({**p, "reason": "已退市/无数据"})
            continue
        dts = pd.to_datetime(g["trade_date"]).to_numpy()
        # 防御：buy_date 理论上已是真实交易日（台账保证），但解析失败也要响亮、
        # 点名 symbol 并跳过该笔（既不静默 keep，也不整脚本崩）。
        try:
            bd = np.datetime64(pd.Timestamp(p["buy_date"]))
        except (ValueError, TypeError) as e:
            print(f"[warn] 持仓 {sym} 的 buy_date={p['buy_date']!r} 无法解析，跳过该笔：{e}")
            continue
        mask = (dts > bd) & (dts <= D)
        if not mask.any():
            keep.append(p)
            continue
        days = int(mask.sum())
        hi = g["high"].to_numpy(float)[mask].max()
        lo = g["low"].to_numpy(float)[mask].min()
        # cur：D 日无该股行情（停牌）时退化为最后一个可用收盘价 + warning
        close_arr = g["close"].to_numpy(float)
        arr = close_arr[dts == D]
        if len(arr):
            cur = float(arr[0])
        else:
            cur = float(close_arr[-1])
            print(f"[warn] {sym} 在 {d_str} 无行情（停牌?），"
                  f"退化用最后收盘价 {cur:.2f}")
        entry = float(p["buy_price"])
        reason = None
        if lo <= entry * (1 - a.stop_loss):
            reason = f"止损 -{a.stop_loss:.0%}"
        elif hi >= entry * (1 + a.take_profit):
            reason = f"止盈 +{a.take_profit:.0%}"
        elif days >= a.max_hold:
            reason = f"到期 {days}日"
        if reason:
            sell_rows.append({**p, "days": days, "cur": cur,
                              "ret": cur / entry - 1.0, "reason": reason})
        else:
            p["days"] = days
            keep.append(p)

    # ── ② 买入候选 ──
    held = {str(p["symbol"]) for p in keep}
    cands = []
    mkt_px = []          # 全市场在 D 日的收盘价，用于资金体检（候选只有几只，不够算分布）
    vr_all = {}          # 全市场当日量比，用于算分位（候选太少算不出有意义的分位）
    for sym, g in book.items():
        if sym in held:
            continue
        dts = pd.to_datetime(g["trade_date"]).to_numpy()
        # 🔴 必须锚定「全市场最新交易日 D」：
        #   下面的 ``sig[-1]`` 只是**该股自己最后一根 bar** 的信号。停牌股的最后一根
        #   可能是几天前 —— 那样就会拿陈旧信号去开明天的仓，而它明天很可能没有开盘价
        #   可成交。daily_picks 用 ``panel[sym]['pos'].get(D)`` 天然排除了这种情形，
        #   本工具此前没有，属两条链路的行为分叉（2026-11-30 复核发现）。
        #   当日实测污染 0 只，但那是数据巧合，不能依赖。
        if dts[-1] != D:
            continue
        if dts[-1] == D:
            mkt_px.append(float(g["close"].to_numpy(float)[-1]))
        f = compute_features(g, params)
        if dts[-1] == D:
            _vr = float(f["vol_ratio"].to_numpy(float)[-1])
            if np.isfinite(_vr):
                vr_all[sym] = _vr
        sig = generate_signals(g, params)
        if not sig.any():
            continue
        # 只在最新交易日 D 有信号才纳入
        if not sig[-1]:
            continue
        sc = scorer(f, sig)[-1]
        if not np.isfinite(sc):
            continue
        px = float(g["close"].to_numpy(float)[-1])
        cands.append((float(sc), sym, px))
    cands.sort(key=lambda x: -x[0])

    # ── ②b 龙虎榜黑名单（默认剔除）+ 量比分位标注 ──
    lhb_set = set() if a.keep_lhb else recent_lhb_symbols(
        days=a.lhb_days, asof=pd.Timestamp(D).date())
    n_lhb_cut = 0
    if lhb_set:
        _before = len(cands)
        cands = [c for c in cands if c[1] not in lhb_set]
        n_lhb_cut = _before - len(cands)
    vr_rank = pd.Series(vr_all).rank(pct=True) if vr_all else pd.Series(dtype=float)
    tag = f"近 {a.lhb_days} 日龙虎榜"
    print(f"[过滤] {tag}：剔除 {n_lhb_cut} 只候选"
          f"（{'--keep-lhb 已开启，不剔除' if a.keep_lhb else '默认剔除，--keep-lhb 可保留'}）")

    # ── ③ 资金与股数 ──
    mv = 0.0
    for p in keep:
        g = book.get(str(p["symbol"]))
        if g is None:
            continue
        dts = pd.to_datetime(g["trade_date"]).to_numpy()
        arr = g["close"].to_numpy(float)[dts == D]
        if len(arr):
            mv += float(arr[0]) * int(p["shares"])
    equity = float(cash) + mv
    # 每仓目标额度：显式指定则用它，否则按权益均分
    target_slot = a.per_slot if a.per_slot > 0 else equity / slots
    print(f"估值：持仓市值 {mv:,.0f}   总权益 {equity:,.0f}   "
          f"仓位上限 {slots}   每仓目标 {target_slot:,.0f}\n")

    room = slots - len(keep)
    if a.top_n:
        room = min(room, a.top_n)
    buy_rows = []
    skipped_cash = []      # 一手都买不起（高价股）
    budget_left = float(cash)
    # 遍历全部候选（不再只取前 room 个）—— 买不起的跳过，空位让给后面的
    for sc, sym, px in cands:
        if len(buy_rows) >= room:
            break
        ref = round(px * (1 + SLIPPAGE), 2)          # 次日开盘买入的参考价（含滑点）
        # 关键：额度按「剩余现金 / 剩余空位」动态算，
        # 否则先买的几只（可能是高价股）会把钱花光，后面的只能干看着
        room_left = room - len(buy_rows)
        allow = min(target_slot, budget_left / max(room_left, 1))
        shares = lot_size(ref, allow)
        if shares <= 0:
            skipped_cash.append((sym, names.get(sym, ""), ref))
            continue
        gross = shares * ref
        cost = buy_cost(gross)
        while gross + cost > budget_left and shares > 0:
            shares -= 100
            gross = shares * ref
            cost = buy_cost(gross) if shares > 0 else 0.0
        if shares <= 0:
            skipped_cash.append((sym, names.get(sym, ""), ref))
            continue
        budget_left -= gross + cost
        _vrp = float(vr_rank.get(sym, np.nan)) if len(vr_rank) else np.nan
        buy_rows.append({
            "symbol": sym, "name": names.get(sym, ""), "ref_price": ref,
            "shares": shares, "amount": round(gross, 2), "cost": round(cost, 2),
            "score": round(sc, 4),
            # 🔴 列名从 ``vr_pct`` 改为 ``vr5_pct``：同一天 daily_picks 的 CSV 里也有一个
            #    ``vr_pct``，但那是 **volume / MA20(不含当日)** 的全市场分位；
            #    这里的 ``vol_ratio`` 是 **volume / MA5(shift1)**（策略信号自己的量比口径）。
            #    同名不同义，两边数字差 30~60%（实测 000401：0.664 对 1.056）——
            #    这正是「参数名会撒谎」那一类坑，改名止血。
            "vr5_pct": None if not np.isfinite(_vrp) else round(_vrp * 100),
            "lhb": "🐯" if sym in lhb_set else "",
        })

    # ── ④ 输出 ──
    print("=" * 78)
    print(f"【卖出清单】{len(sell_rows)} 笔（下一交易日开盘执行）")
    print("=" * 78)
    if sell_rows:
        df_s = pd.DataFrame(sell_rows)
        cols = [c for c in ["symbol", "name", "buy_date", "buy_price", "shares",
                            "cur", "ret", "days", "reason"] if c in df_s.columns]
        df_s = df_s[cols].copy()
        if "ret" in df_s:
            df_s["ret"] = df_s["ret"].map(lambda v: f"{v:+.2%}")
        print(df_s.to_string(index=False))
    else:
        print("  （无）")

    print()
    print("=" * 78)
    print(f"【买入清单】{len(buy_rows)} 笔（候选 {len(cands)} 只，空位 {slots - len(keep)}）")
    print("=" * 78)
    if buy_rows:
        df_b = pd.DataFrame(buy_rows)
        print(df_b.to_string(index=False))
        need = df_b['amount'].sum() + df_b['cost'].sum()
        print(f"\n合计需用资金 {need:,.0f}   （可用现金 {cash:,.0f}，"
              f"剩余 {cash - need:,.0f}）")
        print(f"平均单仓 {need / len(buy_rows):,.0f} 元")
        print(ranking_disclaimer())
        print("⚠️ 次日开盘若遇涨停（一字板）则买不进，该笔放弃即可，不必追。")
    else:
        print("  （无）")
    if skipped_cash:
        print(f"\n  因现金不足跳过 {len(skipped_cash)} 只（1 手都买不起）：")
        for sym, nm, ref in skipped_cash[:10]:
            need1 = ref * 100
            print(f"    {sym} {nm}  {ref:.2f} 元 → 1 手需 {need1:,.0f} 元")
        if len(skipped_cash) > 10:
            print(f"    ... 另 {len(skipped_cash) - 10} 只")
        print(f"  → 若要吃下这些，需把每仓额度提到 "
              f"{max(r[2] for r in skipped_cash) * 100:,.0f} 元，"
              f"或降低 --slots 集中资金")

    # ── 容量/资金体检 ──
    print()
    print("=" * 78)
    print("【资金体检】")
    print("=" * 78)
    if mkt_px:
        px_med = float(np.median(mkt_px))
        px_p75 = float(np.percentile(mkt_px, 75))
        px_p90 = float(np.percentile(mkt_px, 90))
        print(f"  全市场 {len(mkt_px)} 只在 D 日有行情：股价中位 {px_med:.2f} / "
              f"P75 {px_p75:.2f} / P90 {px_p90:.2f} 元")
        for n in (30, 50, 100, 200, 400):
            print(f"    持满 {n:>3} 仓（各买 1 手）：中位价需 "
                  f"{px_med * 100 * n:>10,.0f} 元，P75 价需 {px_p75 * 100 * n:>10,.0f} 元")
        afford_med = int(cash // (px_med * 100))
        print(f"\n  当前现金 {cash:,.0f}：按中位股价够开 {afford_med} 仓，"
              f"按 P75 够开 {int(cash // (px_p75 * 100))} 仓（设定上限 {slots}）")
        if afford_med < slots:
            print(f"  ⚠️ 资金撑不起 {slots} 仓 —— 要么加钱，要么把 --slots 降到 "
                  f"{max(afford_med // 10 * 10, 10)} 左右")
    print(f"  参考：日均信号 {SIGNALS_PER_DAY['median']:.0f} 个（中位）/ "
          f"{SIGNALS_PER_DAY['mean']:.0f} 个（均值，P90 {SIGNALS_PER_DAY['p90']:.0f}）")
    print(f"  稳态持仓 ≈ min(仓位上限 {slots}, 日均信号 × 持仓天数 {a.max_hold})")
    print(f"  建仓期：从 {len(keep)} 只建到 {slots} 只，按日均信号需约 "
          f"{(slots - len(keep)) / max(SIGNALS_PER_DAY['median'], 1):.0f} 个交易日"
          f"（中位口径）")

    print()
    print("=" * 78)
    print(f"【持仓保留】{len(keep)} 只")
    print("=" * 78)
    if keep:
        df_k = pd.DataFrame(keep)
        cols = [c for c in ["symbol", "name", "buy_date", "buy_price", "shares", "days"]
                if c in df_k.columns]
        print(df_k[cols].to_string(index=False))

    # ── ⑤ 落盘 ──
    stamp = d_str.replace("-", "")
    out_b = OUT_DIR / f"_orders_buy_{stamp}.csv"
    out_s = OUT_DIR / f"_orders_sell_{stamp}.csv"
    pd.DataFrame(buy_rows).to_csv(out_b, index=False, encoding="utf-8-sig")
    pd.DataFrame(sell_rows).to_csv(out_s, index=False, encoding="utf-8-sig")
    print(f"\n买入清单 → {out_b}")
    print(f"卖出清单 → {out_s}")

    # ── ⑥ 提交：写 PENDING 挂单台账（次日开盘结算为真实成交）──
    if a.commit:
        seq_counter: dict = {}
        order_rows = []
        for r in sell_rows:
            sym = str(r["symbol"])
            cur = float(r.get("cur", r["buy_price"]))
            plan_px = round(cur * (1 - SLIPPAGE), 2)
            order_rows.append({
                "ledger_id": _next_ledger_id(seq_counter, "SELL", d_str, sym),
                "symbol": sym, "name": r.get("name"), "side": "SELL",
                "status": "PENDING", "plan_date": d_str, "trade_date": None,
                "plan_price": plan_px, "price": None, "shares": int(r["shares"]),
                "fee": 0.0, "amount": None, "reason": r.get("reason"), "mode": MODE,
            })
        for r in buy_rows:
            sym = str(r["symbol"])
            order_rows.append({
                "ledger_id": _next_ledger_id(seq_counter, "BUY", d_str, sym),
                "symbol": sym, "name": r.get("name"), "side": "BUY",
                "status": "PENDING", "plan_date": d_str, "trade_date": None,
                "plan_price": r["ref_price"], "price": None, "shares": int(r["shares"]),
                "fee": 0.0, "amount": None, "reason": None, "mode": MODE,
            })
        if order_rows:
            n = insert_trade_ledger(pd.DataFrame(order_rows), mode=MODE)
            print(f"\n[commit] 已写入 {n} 笔 PENDING 挂单 → trade_ledger（mode={MODE}）")
        else:
            print("\n[commit] 无买/卖挂单，台账未变。")
        print(f"  其中 买入 {len(buy_rows)} 笔 / 卖出 {len(sell_rows)} 笔，"
              f"plan_date={d_str}")
        print("  注：pending 挂单将在【下一次运行】时按真实开盘价结算为 FILLED。")
    else:
        print("\n（未提交：加 --commit 才会写入 PENDING 挂单台账）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
