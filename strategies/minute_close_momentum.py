"""
分钟策略一：尾盘动量（形态 A —— 用分钟线优化买点，持有跨日）

为什么是这个形态
----------------
A 股 T+1，今天买的股票今天卖不掉。所以分钟级在 A 股**唯一现实**的用法不是"日内来回做"，
而是：日线层决定买什么，分钟层决定**今天什么价位买**，然后持有到 T+1 及以后。

本策略在尾盘（默认 14:30–14:55）找"温和放量上攻、站上日内 VWAP"的标的买入，
次日按止盈/止损/最长持有天数卖出 —— 全程手动下单都来得及。

信号必须在**前复权价**上计算（消除除权跳空），而成交/涨跌停判定交给引擎用**原始价**处理，
两者不要混用。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

__all__ = ["DEFAULT_PARAMS", "generate_signals"]


DEFAULT_PARAMS = {
    "window": ("14:30", "14:55"),
    "min_gain": 0.005,    # 当日涨幅下限（剔除弱势）
    "max_gain": 0.060,    # 涨幅上限（不追高、避开逼近涨停）
    "vol_mult": 1.5,      # 末根量 ≥ 当日此前均量的倍数
    "require_above_vwap": True,
    "require_red": True,  # 当日收阳（close > 当日 open）
}


def _hhmm(t) -> int:
    return t.hour * 60 + t.minute


def generate_signals(df: pd.DataFrame, params: dict | None = None) -> pd.Series:
    """返回与 df 对齐的 bool Series：True = 该根 K 线产生买入信号。

    df: 前复权 5 分钟线，含 ts / open / high / low / close / volume / amount
    """
    p = dict(DEFAULT_PARAMS)
    if params:
        p.update(params)

    d = df.sort_values("ts").reset_index(drop=True).copy()
    ts = pd.to_datetime(d["ts"])
    d["date"] = ts.dt.date

    # 日内 VWAP（累计成交额 / 累计成交量）
    cum_amt = d.groupby("date")["amount"].cumsum()
    cum_vol = d.groupby("date")["volume"].cumsum()
    d["vwap"] = cum_amt / cum_vol.replace(0, np.nan)

    # 当日开盘、前一日收盘（均以前复权价计）
    d["day_open"] = d.groupby("date")["open"].transform("first")
    last_close = d.groupby("date")["close"].last()
    d["prev_close"] = d["date"].map(last_close.shift(1))

    # 末根量 vs 当日此前均量
    cnt = d.groupby("date").cumcount()
    exp_vol = (cum_vol - d["volume"]) / cnt.replace(0, np.nan)
    d["vol_ratio"] = d["volume"] / exp_vol.replace(0, np.nan)

    gain = d["close"] / d["prev_close"] - 1

    a = int(p["window"][0][:2]) * 60 + int(p["window"][0][3:])
    b = int(p["window"][1][:2]) * 60 + int(p["window"][1][3:])
    in_win = ts.apply(lambda t: a <= _hhmm(t) <= b)

    sig = (
        in_win
        & (gain >= p["min_gain"])
        & (gain <= p["max_gain"])
        & (d["vol_ratio"] >= p["vol_mult"])
    )
    if p["require_above_vwap"]:
        sig &= d["close"] > d["vwap"]
    if p["require_red"]:
        sig &= d["close"] > d["day_open"]

    return sig.fillna(False).to_numpy(dtype=bool)
