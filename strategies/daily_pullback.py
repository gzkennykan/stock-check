# -*- coding: utf-8 -*-
"""
日线策略二：大涨后缩量回踩（pullback）—— **首个通过置换检验的策略**。

来历（不要跳过这段）
--------------------
前两个策略都死在同一个判据上，本策略是第三个：

1. 分钟「尾盘动量」：样本外 54 组参数**全负** —— 摩擦 0.312% 吃掉了 0.29% 的 alpha。
2. 日线「放量上涨」：样本外 106/108 组为正、最佳 +2.447%，**看起来很好**；
   但置换检验（**stock_timing** 口径，打乱该股自己的信号日期）：
   随机 +0.7998%±0.0602%，真实 +0.7292%，**z = −1.17，百分位 0/8**
   → 那 +2.447% 全是 2025-2026 牛市的 β；即该条件相对「**该股随机日**买入」并无优势
     （stock_timing 口径）。其**选股 alpha 属 universe 口径，当时未测** ——
     故当年据此说「选股条件本身是负 alpha」是**口径越界**，不可再沿用。
3. 本策略：置换检验 z = +9.72（8/8 百分位）—— ⚠️ **这是「逐股层择时」口径**
   （打乱该股自己的信号日期；见 ``analysis/significance.py::CONTROL_MODES``），
   测的是「该股回踩日买 vs 该股随机日买」；**不是选股 alpha 的决策口径**。
   样本内外都为正，**参数高原稳健**。

⚠️ 核心教训：**样本外收益不是有效判据，置换检验才是。**
   牛市里任何"买入并持有 N 天"的策略样本外都会赚钱。

信号定义（有经济学依据，不是纯数据挖掘）
----------------------------------------
  前一日涨幅 ≥ prev_min（大涨）
  且 当日涨幅落在 [cur_lo, cur_hi]（小幅回调或整理，不深跌）
  且 当日量比 ≤ vol_max（缩量 = 主力没出货）

  即 A 股常说的「放量上攻后缩量回踩 / 洗盘」。
  符合常识：大涨后若是放量下跌，多半是出货；缩量小跌才是洗盘。

全部在**前复权价**上计算；信号 d 日收盘产生 → d+1 日开盘成交（无未来函数）。

实测（1800 只，1800 只样本、8 次置换）—— ⚠️ **逐股择时口径**
------------------------------------------------------------------
  allowup 参数：真实 +1.759%/笔（内 +0.845% 外 +3.548%），随机 +0.782%，z=+9.72
  8 个邻近变体全部 z>3（详见 backtest/_alpha_plateau.txt），是高原不是尖峰。

  上面这个 z=+9.72 测的是**个股择时**（该股回踩日买 vs 该股随机日买），
  **不是**「选这只股」的选股 alpha。选股 alpha 的唯一决策口径是**组合层
  universe 对照**（改买全市场随机股）：**+0.0818%/笔，z=+2.48（8/8）**，
  来回成本 0.312% 是其 **3.8 倍**（来源：backtest/_portfolio_conclusion.md:36,80-86）。
  ⚠️ 两者**样本量不同**（此处 1800 只 / 8 次置换；决策口径 4917 只 / 1251 交易日，
  截至 2026-09-28；当前库已增至 4922 只 / 1254 交易日）
  → **z 值不可直接比较**。权威口径集中定义于 ``analysis/significance.py``。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

__all__ = ["DEFAULT_PARAMS", "PRESETS", "generate_signals", "compute_features"]


DEFAULT_PARAMS = {
    "prev_min": 0.03,      # 前一日涨幅下限
    "cur_lo": -0.02,       # 当日涨幅下限（负=回调）
    "cur_hi": 0.01,        # 当日涨幅上限
    "vol_max": 0.9,        # 当日量比上限（相对过去 5 日均量）
    "vol_window": 5,
}

# 高原测试中表现最好的几组，可直接用于对比/集成
PRESETS = {
    "allowup":  {"prev_min": 0.03, "cur_lo": -0.02, "cur_hi": 0.01, "vol_max": 0.9},
    "base":     {"prev_min": 0.03, "cur_lo": -0.02, "cur_hi": 0.00, "vol_max": 0.9},
    "deep":     {"prev_min": 0.03, "cur_lo": -0.03, "cur_hi": 0.00, "vol_max": 0.9},
    "prev05":   {"prev_min": 0.05, "cur_lo": -0.02, "cur_hi": 0.00, "vol_max": 0.9},
    "vol08":    {"prev_min": 0.03, "cur_lo": -0.02, "cur_hi": 0.00, "vol_max": 0.8},
    "novol":    {"prev_min": 0.03, "cur_lo": -0.02, "cur_hi": 0.00, "vol_max": None},
}


def compute_features(d: pd.DataFrame, params: dict) -> pd.DataFrame:
    p = dict(DEFAULT_PARAMS)
    p.update(params or {})

    out = d.sort_values("trade_date").reset_index(drop=True).copy()
    close = out["close"].astype(float)
    vol = out["volume"].astype(float)

    gain = close / close.shift(1) - 1.0
    out["gain"] = gain
    out["prev_gain"] = gain.shift(1)                 # 只用 d-1 及之前 → 无未来函数
    out["vol_ma"] = vol.rolling(p["vol_window"]).mean().shift(1)
    out["vol_ratio"] = vol / out["vol_ma"].replace(0, np.nan)
    return out


def generate_signals(df: pd.DataFrame, params: dict | None = None) -> np.ndarray:
    """返回与 df 对齐的 bool 数组：True = 该日收盘产生买入信号。"""
    p = dict(DEFAULT_PARAMS)
    p.update(params or {})

    f = compute_features(df, p)
    sig = ((f["prev_gain"] >= p["prev_min"])
           & (f["gain"] >= p["cur_lo"])
           & (f["gain"] <= p["cur_hi"]))
    if p.get("vol_max") is not None:
        sig &= (f["vol_ratio"] <= p["vol_max"])
    return sig.fillna(False).to_numpy(dtype=bool)
