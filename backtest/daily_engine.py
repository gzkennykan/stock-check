# -*- coding: utf-8 -*-
"""
日线级向量化回测引擎（承接分钟策略失败后的方案 1：拉长持仓周期摊薄摩擦）。

为什么要转到日线
----------------
分钟策略实测：来回摩擦 0.312%（手续费 0.112% + 滑点 0.2%），
而持仓 1~3 天的差额只有约 0.29% —— 差一点点，永远填不平。
⚠️ 该 0.29% 的口径是 **个股择时 | stock_timing**（随机信号取该股自身的尾盘 bar，
见 tools/run_minute_backtest.py:122-128），**不是**选股 alpha；选股 alpha 的唯一
决策口径是组合层 universe 对照（+0.0818%/笔，z=+2.48；analysis/significance.py）。
摩擦是**按次数**收的，alpha 大致**随时间**累积。把持仓拉到 5~20 个交易日，
同样的 0.31% 就被摊薄到每天 0.02%~0.06%，这是最直接的破局路径。
附带好处：日线有 5 年 / 1250 个交易日（分钟线只有 70 天），样本内/外切分终于可用。

与分钟引擎的三点差异
--------------------
1. **信号在 d 日收盘产生，d+1 日开盘成交**（同样是「下一根开盘」，只是周期换日）
2. 涨跌停用**原始价**判定（见下）
3. 支持**移动止损**（trailing stop）—— 长持仓没有它守不住浮盈

价格口径（关键，别搞混）
------------------------
daily_kline 里存的**全部是前复权价**（已用 materialize_qfq.py 物化，
`source` 字段只表示导入来源，与价格口径无关 —— 实测茅台 2021-08-02
TDX 原始 1755.00 vs 库内 1516.82）。

  - 信号、收益率  → 用前复权价（消除除权跳空，收益率含分红再投资）
  - 涨跌停、成交  → 必须用**原始价**换算：
        raw[d]         = qfq[d] × f_L / f[d]
        limit_up_raw   = round(prev_raw_close × (1+pct), 2)
        limit_up_qfq   = limit_up_raw × f[d] / f_L     ← 换回 qfq 空间再比较

  不换算的后果：除权日 qfq 比值会被 f[d]/f[d-1] 放大，
  一个 10% 的涨停在除权日看起来像 +12.4%，涨跌停判定全错。

用法
----
    from backtest.daily_engine import backtest_daily, DailyConfig, load_daily_book
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from backtest.minute_model import (
    SLIPPAGE, limit_pct, try_buy, try_sell,
)

__all__ = ["DailyConfig", "market_of", "prepare_daily", "backtest_daily", "summarize"]


@dataclass
class DailyConfig:
    init_cash: float = 1_000_000.0
    per_trade_pct: float = 1.0          # 单笔最多动用资金比例
    max_hold_days: int = 10             # 最多持有几个交易日
    stop_loss: float | None = 0.08      # 止损（相对成本价）
    take_profit: float | None = 0.15    # 止盈
    trailing_stop: float | None = None  # 移动止损：从最高价回撤该比例即卖
    slippage: float = SLIPPAGE
    max_hold_bars: int | None = None    # 兼容字段，日线不用


def market_of(symbol: str) -> str:
    """按代码前缀判定市场（daily_kline 无 market 列，stock_info.market 实测全 NULL）。"""
    s = str(symbol).zfill(6)
    if s[0] == "6":
        return "sh"
    if s[:2] in ("43", "83", "87", "88", "92"):
        return "bj"
    return "sz"


def prepare_daily(df: pd.DataFrame, symbol: str, name: str | None = None) -> pd.DataFrame:
    """给单只股票的日线补 raw 价 / 涨跌停（qfq 空间）/ 前收。

    df 需含：trade_date, open, high, low, close, volume, factor
    （open/high/low/close/volume 为前复权价）
    """
    d = df.sort_values("trade_date").reset_index(drop=True).copy()
    f = d["factor"].astype(float).to_numpy()
    f_L = float(f[-1]) if len(f) else 1.0
    if f_L <= 0:
        f_L = 1.0

    # ── 还原原始价 ──
    ratio = f_L / np.where(f > 0, f, 1.0)          # raw = qfq × f_L / f
    for c in ("open", "high", "low", "close"):
        d["raw_" + c] = d[c].astype(float).to_numpy() * ratio

    # 原始前收（上一交易日原始收盘；首日用当日原始开盘兜底）
    prev_raw_close = d["raw_close"].shift(1)
    d["prev_raw_close"] = prev_raw_close.fillna(d["raw_open"])

    # ── 涨跌停：先按原始价算，再换算回 qfq 空间 ──
    pct = limit_pct(symbol, market_of(symbol), name)
    pc = d["prev_raw_close"].astype(float).to_numpy()
    lu_raw = np.round(pc * (1 + pct) + 1e-9, 2)
    ld_raw = np.round(pc * (1 - pct) + 1e-9, 2)
    back = f / f_L                                  # qfq = raw × f / f_L
    d["limit_up"] = lu_raw * back
    d["limit_down"] = ld_raw * back

    # 前复权前收（用于信号里的「当日涨幅」，无除权跳空）
    d["prev_close"] = d["close"].shift(1)
    return d


def backtest_daily(df: pd.DataFrame, signals, symbol: str,
                   name: str | None = None, cfg: DailyConfig | None = None) -> dict:
    """对单只股票跑日线回测。

    signals: 与 df 对齐的 bool 序列（第 d 日收盘产生买入信号，d+1 开盘成交）
    """
    cfg = cfg or DailyConfig()
    d = prepare_daily(df, symbol, name)

    sig = (d[signals].to_numpy(dtype=bool) if isinstance(signals, str)
           else np.asarray(signals, dtype=bool))
    if len(sig) != len(d):
        raise ValueError(f"signals 长度 {len(sig)} 与 bars {len(d)} 不一致")

    n = len(d)
    dates = pd.to_datetime(d["trade_date"]).to_numpy()
    op = d["open"].to_numpy(float)          # 前复权开盘 —— 收益率口径
    hi = d["high"].to_numpy(float)
    lo = d["low"].to_numpy(float)
    lu = d["limit_up"].to_numpy(float)      # 已换算到前复权空间
    ld = d["limit_down"].to_numpy(float)

    cash, shares = cfg.init_cash, 0
    entry_price, buy_date, hold_days = 0.0, None, 0
    peak_price = 0.0
    pending_buy = pending_sell = False
    trades: list[dict] = []

    for i in range(n):
        # ── ① 用第 i 日开盘执行上一日收盘产生的挂单 ──
        if pending_buy and shares == 0:
            r = try_buy(op[i], lu[i], cash * cfg.per_trade_pct, cfg.slippage)
            if r.filled:
                shares, entry_price = r.shares, r.price
                cash -= r.gross + r.cost
                buy_date, hold_days, peak_price = dates[i], 0, r.price
                trades.append({
                    "symbol": symbol, "market": market_of(symbol),
                    "buy_date": dates[i], "buy_price": r.price,
                    "shares": r.shares, "buy_cost": r.cost,
                })
            pending_buy = False
        elif pending_sell and shares > 0:
            if buy_date is not None and dates[i] > buy_date:     # T+1
                r = try_sell(op[i], ld[i], shares, cfg.slippage)
                if r.filled:
                    t = trades[-1]
                    t.update({
                        "sell_date": dates[i], "sell_price": r.price,
                        "sell_cost": r.cost,
                        "pnl": (r.price - entry_price) * shares - r.cost - t["buy_cost"],
                        "ret": (r.price - entry_price) / entry_price,
                        "hold_days": hold_days,
                    })
                    cash += r.gross - r.cost
                    shares, entry_price, buy_date = 0, 0.0, None
                    pending_sell = False
            # 跌停/未到 T+1 → 保持挂单，下一日继续试

        # ── ② 用第 i 日及之前的信息评估 ──
        if shares > 0:
            peak_price = max(peak_price, hi[i])
            hit_stop = cfg.stop_loss is not None and lo[i] <= entry_price * (1 - cfg.stop_loss)
            hit_tp = cfg.take_profit is not None and hi[i] >= entry_price * (1 + cfg.take_profit)
            hit_trail = (cfg.trailing_stop is not None
                         and lo[i] <= peak_price * (1 - cfg.trailing_stop))
            too_long = hold_days >= cfg.max_hold_days
            if (hit_stop or hit_tp or hit_trail or too_long) and not pending_sell:
                pending_sell = True
        elif not pending_buy and sig[i]:
            pending_buy = True

        if i + 1 < n and dates[i + 1] != dates[i] and shares > 0:
            hold_days += 1

    open_pos = None
    if shares > 0:
        open_pos = {"symbol": symbol, "shares": shares, "entry_price": entry_price,
                    "last_close": float(d["close"].iloc[-1])}

    closed = [t for t in trades if "sell_price" in t]
    return {"trades": pd.DataFrame(closed), "open_position": open_pos,
            "final_cash": cash, "cfg": cfg}


def summarize(results: list[dict], init_cash: float | None = None) -> dict:
    """汇总多只股票的回测结果。"""
    frames = [r["trades"] for r in results if r["trades"] is not None and len(r["trades"])]
    if not frames:
        return {"trades": 0}
    t = pd.concat(frames, ignore_index=True)
    pnl = t["pnl"] if "pnl" in t else pd.Series(dtype=float)
    ret = t["ret"] if "ret" in t else pd.Series(dtype=float)
    base = init_cash or (results[0]["cfg"].init_cash if results else 1_000_000)
    total_pnl = float(pnl.sum())
    return {
        "trades": int(len(t)),
        "win_rate": round(float((pnl > 0).mean()), 4),
        "total_pnl": round(total_pnl, 2),
        "net_per_trade": round(total_pnl / len(t) / base, 6) if base else 0.0,
        "avg_ret": round(float(ret.mean()), 6),
        "median_ret": round(float(ret.median()), 6),
        "avg_hold_days": round(float(t["hold_days"].mean()), 2) if "hold_days" in t else 0.0,
        "total_cost": round(float(t["buy_cost"].sum() + t["sell_cost"].sum()), 2)
                      if {"buy_cost", "sell_cost"} <= set(t.columns) else 0.0,
        "open_positions": sum(1 for r in results if r.get("open_position")),
    }
