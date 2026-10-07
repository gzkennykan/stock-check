# -*- coding: utf-8 -*-
"""
日线策略一：放量上涨（分钟「尾盘动量」的日线版本，方案 1）。

为什么从分钟搬到日线
--------------------
分钟版实测：置换检验 z=+5.80 —— ⚠️ 口径为 **个股择时 | stock_timing**
（打乱该股自己的信号时刻，同一尾盘时段、同样信号数量；见
``analysis/significance.py::CONTROL_MODES``）。它测的是个股择时，**不是选股 alpha**；
「选股 alpha」的唯一决策口径是组合层 universe 对照（+0.0818%/笔，z=+2.48）。
该差额约 +0.29%/笔，但持仓只有 1~3 天，来回摩擦 0.312% 摊不开 —— 样本外 54 组参数 0 组为正。

摩擦按**次数**收，alpha 大致随**时间**累积。
把持仓拉到 5~20 个交易日，0.31% 就被摊薄到每天 0.02%~0.06%。

信号逻辑（与分钟版同源，只是周期换成日）
----------------------------------------
当日收盘满足：
  1. 涨幅落在 [min_gain, max_gain]（温和上涨，不追高、不接弱）
  2. 成交量 ≥ 过去 N 日均量 × vol_mult（放量）
  3. 收阳（close > open）
  4. 可选：收盘站上 MA20（趋势过滤，规避下跌通道里的反弹）

全部在**前复权价**上计算（消除除权假信号）；
信号 d 日收盘产生 → d+1 日开盘成交（无未来函数）。

⚠️ 涨跌停 / 成交判定由 daily_engine 用**原始价**处理，两者不要混用。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

__all__ = ["DEFAULT_PARAMS", "generate_signals", "compute_features"]


DEFAULT_PARAMS = {
    "min_gain": 0.02,        # 当日涨幅下限
    "max_gain": 0.07,        # 涨幅上限（不追高）
    "vol_mult": 1.5,         # 放量倍数
    "vol_window": 5,         # 均量窗口（不含当日）
    "require_red": True,     # 收阳
    "require_above_ma": False,  # 是否要求站上 MA20
    "ma_window": 20,
}


def compute_features(d: pd.DataFrame, params: dict) -> pd.DataFrame:
    """算信号所需的中间量（对单只股票、按日期升序的 DataFrame）。"""
    p = dict(DEFAULT_PARAMS)
    p.update(params or {})

    out = d.sort_values("trade_date").reset_index(drop=True).copy()
    close = out["close"].astype(float)
    vol = out["volume"].astype(float)

    out["prev_close"] = close.shift(1)
    out["gain"] = close / out["prev_close"] - 1.0

    # 过去 N 日均量（不含当日）→ shift(1) 后再 rolling，避免用到当日
    out["vol_ma"] = vol.rolling(p["vol_window"]).mean().shift(1)
    out["vol_ratio"] = vol / out["vol_ma"].replace(0, np.nan)

    if p["require_above_ma"]:
        out["ma"] = close.rolling(p["ma_window"]).mean()
    out["red"] = close > out["open"].astype(float)
    return out


def generate_signals(df: pd.DataFrame, params: dict | None = None) -> np.ndarray:
    """返回与 df 对齐的 bool 数组：True = 该日收盘产生买入信号。

    df 需含 trade_date / open / close / volume（前复权价）
    """
    p = dict(DEFAULT_PARAMS)
    p.update(params or {})

    f = compute_features(df, p)
    sig = (
        (f["gain"] >= p["min_gain"])
        & (f["gain"] <= p["max_gain"])
        & (f["vol_ratio"] >= p["vol_mult"])
    )
    if p["require_red"]:
        sig &= f["red"]
    if p["require_above_ma"]:
        sig &= f["close"].astype(float) > f["ma"]

    return sig.fillna(False).to_numpy(dtype=bool)
