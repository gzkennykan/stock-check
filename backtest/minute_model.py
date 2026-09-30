"""
A 股分钟级成交与成本模型。

为什么要单独一层
----------------
日线回测里「今天收盘出信号、今天收盘成交」是常见做法，放到分钟级就是**未来函数**：
信号在第 i 根 K 线产生时，第 i 根的收盘价尚未走完，用它的价格成交等于偷看未来。

本模块把下面几条定死，任何分钟级策略都必须经由此层下单：

1. **成交价 = 下一根 K 线的开盘价**（信号在 i，成交在 i+1 open）
2. **涨停不可买**：open[i+1] >= 涨停价 → 该笔作废（不是推迟，是放弃）
3. **跌停不可卖**：open[i+1] <= 跌停价 → 该笔作废，下一根继续尝试
4. **T+1**：买入当日不可卖（A 股硬约束）
5. **100 股整数倍**

费率口径直接复用 config.py（不另起一套）：
    佣金 0.0003（最低 5 元，双边）+ 印花税 0.0005（卖出单边）+ 过户费 0.00001（双边）
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from config import COMMISSION_RATE, STAMP_TAX, TRANSFER_FEE, SLIPPAGE

__all__ = [
    "LIMIT_PCT_MAIN", "LIMIT_PCT_GROWTH", "LIMIT_PCT_BJ", "LIMIT_PCT_ST",
    "limit_pct", "limit_prices", "buy_cost", "sell_cost",
    "round_price", "lot_size", "ExecResult", "try_buy", "try_sell",
]

LIMIT_PCT_MAIN = 0.10     # 沪深主板
LIMIT_PCT_GROWTH = 0.20   # 创业板 300/301、科创板 688/689
LIMIT_PCT_BJ = 0.30       # 北交所
LIMIT_PCT_ST = 0.05       # ST / *ST

_GROWTH_PREFIX = ("300", "301", "688", "689")


def _round2(x):
    """对标量或 ndarray 统一四舍五入到分。"""
    arr = np.asarray(x, dtype=float)
    r = np.round(arr + 1e-9, 2)
    return float(r) if np.isscalar(x) or arr.ndim == 0 else r


def round_price(p) -> float:
    """A 股价格最小变动 0.01 元（标量版）。"""
    return float(_round2(p))


def limit_pct(symbol: str, market: str, name: str | None = None) -> float:
    """涨跌停幅度。

    name 含 ST 时优先按 ST 档（5%）。北交所 30%，创业板/科创板 20%，其余 10%。
    """
    if name:
        n = str(name).upper().replace(" ", "")
        if "ST" in n:
            return LIMIT_PCT_ST
    if market == "bj":
        return LIMIT_PCT_BJ
    s = str(symbol).zfill(6)
    if s[:3] in _GROWTH_PREFIX:
        return LIMIT_PCT_GROWTH
    return LIMIT_PCT_MAIN


def limit_prices(prev_close, symbol: str, market: str, name: str | None = None):
    """返回 (涨停价, 跌停价)，四舍五入到分。

    prev_close 可以是标量，也可以是 ndarray（向量化场景）。
    """
    pct = limit_pct(symbol, market, name)
    pc = np.asarray(prev_close, dtype=float)
    return _round2(pc * (1 + pct)), _round2(pc * (1 - pct))


def buy_cost(value: float) -> float:
    """买入总成本：佣金（最低 5 元）+ 过户费。"""
    return max(value * COMMISSION_RATE, 5.0) + value * TRANSFER_FEE


def sell_cost(value: float) -> float:
    """卖出总成本：佣金（最低 5 元）+ 过户费 + 印花税（卖出单边）。"""
    return max(value * COMMISSION_RATE, 5.0) + value * TRANSFER_FEE + value * STAMP_TAX


def lot_size(price: float, cash: float, lot: int = 100) -> int:
    """按可用资金算出可买的整手数（向下取整到 100 股）。"""
    if price <= 0 or cash <= 0:
        return 0
    return int(cash // (price * lot)) * lot


@dataclass
class ExecResult:
    """一次下单尝试的结果。"""
    filled: bool
    shares: int = 0
    price: float = 0.0        # 含滑点后的实际成交价
    gross: float = 0.0        # 成交额（未扣费）
    cost: float = 0.0         # 总费用
    reason: str = ""          # 未成交原因


def try_buy(open_price: float, limit_up: float, cash: float,
            slippage: float = SLIPPAGE, max_pct_of_cash: float = 1.0) -> ExecResult:
    """在下一根 K 线的开盘价尝试买入。

    open_price: 下一根 K 线开盘价（原始价）
    limit_up:   当日涨停价
    """
    if open_price >= limit_up:
        return ExecResult(False, reason="涨停无法买入")
    price = round_price(open_price * (1 + slippage))
    budget = cash * max_pct_of_cash
    shares = lot_size(price, budget)
    if shares <= 0:
        return ExecResult(False, reason="资金不足一手")
    gross = shares * price
    cost = buy_cost(gross)
    if gross + cost > cash:
        # 费用吃掉了预算，退一手
        shares -= 100
        if shares <= 0:
            return ExecResult(False, reason="含费用后资金不足")
        gross = shares * price
        cost = buy_cost(gross)
    return ExecResult(True, shares, price, gross, cost, "买入")


def try_sell(open_price: float, limit_down: float, shares: int,
             slippage: float = SLIPPAGE) -> ExecResult:
    """在下一根 K 线的开盘价尝试卖出。"""
    if shares <= 0:
        return ExecResult(False, reason="无持仓")
    if open_price <= limit_down:
        return ExecResult(False, reason="跌停无法卖出")
    price = round_price(open_price * (1 - slippage))
    gross = shares * price
    cost = sell_cost(gross)
    return ExecResult(True, shares, price, gross, cost, "卖出")
