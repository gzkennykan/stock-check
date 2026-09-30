"""
分钟级向量化回测引擎（A 股、单标的、单仓位）。

与日线回测的三点本质差异
------------------------
1. **成交时点**：信号在第 i 根 K 线产生，一律在**第 i+1 根的开盘价**成交。
   绝不许用第 i 根的收盘价成交 —— 那是未来函数。
2. **不可成交的 bar**：涨停买不进、跌停卖不出，该笔**作废**（买入放弃、卖出顺延到下一根继续试）。
3. **T+1**：买入当日不可卖出，执行时会校验 `trade_date > buy_date`。

仓位模型：单标的单仓位（全仓进出），与「信号推送 + 手动下单」的实际执行方式一致 ——
你一次只可能敲一笔单子。

用法
----
    from backtest.minute_engine import backtest_symbol, MinuteConfig
    res = backtest_symbol(df, signals, symbol="000001", market="sz", cfg=MinuteConfig())
    print(res["metrics"])
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from backtest.minute_model import (
    SLIPPAGE, limit_prices, try_buy, try_sell,
)

__all__ = ["MinuteConfig", "prepare_bars", "backtest_symbol", "summarize"]


@dataclass
class MinuteConfig:
    init_cash: float = 1_000_000.0
    per_trade_pct: float = 1.0        # 单笔最多动用的资金比例
    max_hold_days: int = 3            # 最多持有几个交易日（T+1 起算）
    stop_loss: float | None = 0.03    # 止损（相对成本价），None=不设
    take_profit: float | None = 0.05  # 止盈，None=不设
    slippage: float = SLIPPAGE
    # 允许产生买入信号的时间窗（含），用于把策略限制在尾盘等特定时段；
    # None = 全天。格式 "HH:MM"
    signal_window: tuple[str, str] | None = None


def prepare_bars(df: pd.DataFrame, symbol: str, market: str,
                 name: str | None = None) -> pd.DataFrame:
    """补出 prev_close / limit_up / limit_down / bar_index。

    prev_close = 上一个交易日的最后一根收盘价（首日无前收，用当日开盘价兜底）。
    ⚠️ 前收必须用**原始价**算涨跌停，不能用前复权价 —— 涨跌停是按真实价格定的。
       因此调用方若传前复权价，涨跌停判定会失真；建议传原始价做成交判定。
    """
    d = df.sort_values("ts").reset_index(drop=True).copy()
    d["trade_date"] = pd.to_datetime(d["trade_date"]).dt.date

    last_close = d.groupby("trade_date")["close"].last()
    prev = last_close.shift(1)
    d["prev_close"] = d["trade_date"].map(prev)
    d["prev_close"] = d["prev_close"].fillna(d["open"])

    lu, ld = limit_prices(d["prev_close"].values, symbol, market, name)
    d["limit_up"] = lu
    d["limit_down"] = ld
    return d


def _in_window(t, win: tuple[str, str] | None) -> bool:
    if win is None:
        return True
    hm = t.hour * 60 + t.minute
    a = int(win[0][:2]) * 60 + int(win[0][3:])
    b = int(win[1][:2]) * 60 + int(win[1][3:])
    return a <= hm <= b


def backtest_symbol(df: pd.DataFrame, signals, symbol: str, market: str,
                    name: str | None = None, cfg: MinuteConfig | None = None) -> dict:
    """对单只股票跑分钟级回测。

    df:      至少含 ts / trade_date / open / high / low / close 的 5 分钟（或任意分钟）DataFrame
    signals: 与 df 对齐的 bool 序列（第 i 根产生买入信号），或 df 的列名
    """
    cfg = cfg or MinuteConfig()
    d = prepare_bars(df, symbol, market, name)

    if isinstance(signals, str):
        sig = d[signals].to_numpy(dtype=bool)
    else:
        sig = np.asarray(signals, dtype=bool)
        if len(sig) != len(d):
            raise ValueError(f"signals 长度 {len(sig)} 与 bars {len(d)} 不一致")

    n = len(d)
    ts = pd.to_datetime(d["ts"])
    dates = d["trade_date"].to_numpy()
    op = d["open"].to_numpy(float)
    hi = d["high"].to_numpy(float)
    lo = d["low"].to_numpy(float)
    lu = d["limit_up"].to_numpy(float)
    ld = d["limit_down"].to_numpy(float)

    cash = cfg.init_cash
    shares = 0
    entry_price = 0.0
    buy_date = None
    hold_days = 0
    pending_buy = False
    pending_sell = False

    trades: list[dict] = []

    for i in range(n):
        # ── ① 先用第 i 根的开盘价执行上一根的挂单 ──
        if pending_buy and shares == 0:
            r = try_buy(op[i], lu[i], cash * cfg.per_trade_pct, cfg.slippage)
            if r.filled:
                shares = r.shares
                entry_price = r.price
                cash -= r.gross + r.cost
                buy_date = dates[i]
                hold_days = 0
                trades.append({
                    "symbol": symbol, "market": market,
                    "buy_ts": ts.iloc[i], "buy_date": dates[i], "buy_price": r.price,
                    "shares": r.shares, "buy_cost": r.cost,
                })
            pending_buy = False
        elif pending_sell and shares > 0:
            # T+1：买入当日不可卖
            if buy_date is not None and dates[i] > buy_date:
                r = try_sell(op[i], ld[i], shares, cfg.slippage)
                if r.filled:
                    t = trades[-1]
                    t.update({
                        "sell_ts": ts.iloc[i], "sell_date": dates[i], "sell_price": r.price,
                        "sell_cost": r.cost,
                        "pnl": (r.price - entry_price) * shares - r.cost - t["buy_cost"],
                        "ret": (r.price - entry_price) / entry_price,
                        "hold_days": hold_days,
                        "gross": r.gross,
                    })
                    cash += r.gross - r.cost
                    shares = 0
                    entry_price = 0.0
                    buy_date = None
                    pending_sell = False
            # 跌停或未到 T+1 → 保持 pending_sell，下一根继续尝试

        # ── ② 用第 i 根的数据评估信号（只用 i 及之前的信息）──
        if shares > 0:
            hit_stop = cfg.stop_loss is not None and lo[i] <= entry_price * (1 - cfg.stop_loss)
            hit_tp = cfg.take_profit is not None and hi[i] >= entry_price * (1 + cfg.take_profit)
            too_long = hold_days >= cfg.max_hold_days
            if (hit_stop or hit_tp or too_long) and not pending_sell:
                pending_sell = True
        elif not pending_buy and sig[i] and _in_window(ts.iloc[i], cfg.signal_window):
            pending_buy = True

        # 交易日计数：每当换日且持仓，hold_days +1
        if i + 1 < n and dates[i + 1] != dates[i] and shares > 0:
            hold_days += 1

    # 收尾：若还有未平仓，按最后一根收盘价估值（不计费，标记为未平仓）
    open_pos = None
    if shares > 0:
        open_pos = {
            "symbol": symbol, "shares": shares, "entry_price": entry_price,
            "last_close": float(d["close"].iloc[-1]),
        }

    closed = [t for t in trades if "sell_price" in t]
    return {"trades": pd.DataFrame(closed), "open_position": open_pos,
            "final_cash": cash, "cfg": cfg}


def summarize(results: list[dict], init_cash: float | None = None) -> dict:
    """把多只股票的回测结果汇总成绩效指标。"""
    frames = [r["trades"] for r in results if r["trades"] is not None and len(r["trades"])]
    if not frames:
        return {"trades": 0}
    t = pd.concat(frames, ignore_index=True)
    pnl = t["pnl"] if "pnl" in t else pd.Series(dtype=float)
    ret = t["ret"] if "ret" in t else pd.Series(dtype=float)
    wins = int((pnl > 0).sum())
    total_pnl = float(pnl.sum())
    base = init_cash or (results[0]["cfg"].init_cash if results else 1_000_000)
    return {
        "trades": int(len(t)),
        "win_rate": round(wins / len(t), 4) if len(t) else 0.0,
        "total_pnl": round(total_pnl, 2),
        "return_on_cash": round(total_pnl / base, 6) if base else 0.0,
        "avg_ret": round(float(ret.mean()), 6) if len(ret) else 0.0,
        "median_ret": round(float(ret.median()), 6) if len(ret) else 0.0,
        "avg_hold_days": round(float(t["hold_days"].mean()), 2) if "hold_days" in t else 0.0,
        "total_cost": round(float(t["buy_cost"].sum() + t["sell_cost"].sum()), 2)
                      if {"buy_cost", "sell_cost"} <= set(t.columns) else 0.0,
        "open_positions": sum(1 for r in results if r.get("open_position")),
    }
