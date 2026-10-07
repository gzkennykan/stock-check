# -*- coding: utf-8 -*-
"""
Walk-forward（滚动重估）验证器 —— **纯逻辑层（无任何 DB 依赖）**。

为什么需要它
------------
本仓此前的样本内/外切分有两处结构性缺陷：

1. `tools/run_daily_backtest.py:52` 的 `--split-date` 是**自然日**（`2025-01-01`），
   而 `:119-129` 的 `cut()` **只按 `buy_date` 过滤 trades、不切行情 df** ——
   信号/特征会跨切分点泄漏，且自然日切分对含长假的交易日不成立。
2. 整仓没有滚动重估（`walk_forward` 命中 0）：只切一刀，等于用**单一样本**下结论。

本模块把「切窗」与「选择」做成可单测的纯函数；真正的回测/指标由
`tools/walk_forward.py` 编排，指标口径一律走 `analysis.metrics`（夏普/IR 禁止手写）。

关键设计约束（改动前必读）
--------------------------
* **按交易日计数切窗**：`make_windows` 只在**交易日索引**上推进，绝不用
  `pd.Timestamp("2025-01-01")` 之类的自然日比较。含长假的序列边界必须在交易日上精确。
* **train / test 相邻且不重叠**：`test_start` 就是 `train_end` 之后的那一天；
  `test` 长度不足 `test_len` 时**整窗丢弃**（不产出半截窗口）。
* **warmup 隔离**：由调用方（CLI）用 `mask_signals` 把信号限制在窗内，
  再用 `trades_in_span` 只保留 `buy_date` 落在 test 段的成交 ——
  warmup 前缀只用于「让信号函数看得到回看窗口」，其成交绝不计入 test 业绩。
* **标准化只用过去**：任何跨股票/跨时间的 z-score 必须 expanding + shift(1)
  （见 `tools/portfolio_backtest.py:_expand_z`），本模块不提供全样本标准化。
"""
from __future__ import annotations

from collections import Counter
from typing import Hashable, Sequence

import numpy as np
import pandas as pd

__all__ = [
    "make_windows",
    "select_best_params",
    "permutation_z",
    "aggregate_windows",
    "window_rows",
    "mask_signals",
    "trades_in_span",
]


def _sorted_unique(trading_days: Sequence) -> list:
    """升序去重的交易日序列（入参应为 ``datetime.date``/``pd.Timestamp`` 同质序列）。"""
    return sorted(set(trading_days))


def make_windows(trading_days: Sequence, train_len: int,
                 test_len: int, step: int) -> list[dict]:
    """按**交易日计数**切出滚动窗口。

    语义（``i = 0, 1, 2, ...``）::

        train = days[i*step : i*step + train_len]
        test  = days[i*step + train_len : i*step + train_len + test_len]

    返回每项形如::

        {"index": i,
         "train_start": days[a],  "train_end": days[a+train_len-1],
         "test_start":  days[b],  "test_end":  days[b+test_len-1]}

    其中 ``a = i*step``、``b = a + train_len``。因此 ``test_start`` 恒为
    ``train_end`` 的**下一个交易日**（相邻、不重叠）。

    规则:
        * 严格按交易日**索引**推进，与自然日跨度无关（含长假亦然）。
        * ``test`` 不足 ``test_len`` 的窗口被**丢弃**；没有任何完整窗口 → ``[]``。
        * ``step > test_len`` 时相邻窗口的 test 段之间会出现**空档**（允许）。
        * 非正的 ``train_len``/``test_len``/``step`` → ``[]``（防死循环）。

    :param trading_days: 升序去重的交易日序列（``datetime.date`` / ``pd.Timestamp``）。
    :param train_len: train 段交易日数。
    :param test_len: test 段交易日数。
    :param step: 窗口推进步长（交易日数）。
    """
    days = _sorted_unique(trading_days)
    n = len(days)
    if train_len <= 0 or test_len <= 0 or step <= 0:
        return []

    out: list[dict] = []
    i = 0
    while i * step + train_len + test_len <= n:
        a = i * step
        b = a + train_len
        c = b + test_len
        out.append({
            "index": i,
            "train_start": days[a],
            "train_end": days[b - 1],
            "test_start": days[b],
            "test_end": days[c - 1],
        })
        i += 1
    return out


def _tie_key(k: Hashable) -> tuple[str, str]:
    """确定性 tie-break 键：先按类型名、再按 ``str``，对不同类型 key 也可比。"""
    return (type(k).__name__, str(k))


def select_best_params(scores: dict, maximize: bool = True):
    """在 ``{参数标识: 得分}`` 中选出最优参数标识。

    规则:
        * 空输入 → ``None``。
        * ``maximize=True`` 取最大得分，否则取最小。
        * **并列 tie-break 确定性**：在并列最优中取 ``_tie_key`` 最小者
          （对字符串键即字典序最小）—— 保证同样输入永远返回同一 key。

    :param scores: ``{hashable: float}``。
    :param maximize: True = 越大越好（如单笔净收益），False = 越小越好。
    :return: 最优 key，或 ``None``。
    """
    if not scores:
        return None
    items = list(scores.items())
    best_val = (max if maximize else min)(v for _, v in items)
    cands = [k for k, v in items if v == best_val]
    return min(cands, key=_tie_key)


def permutation_z(real: float,
                  null_samples: Sequence[float]) -> tuple[float | None, float | None]:
    """置换检验统计量：``(z, better_fraction)``。

    公式与仓内既有 4 处实现一致::

        z = (real − mean(null)) / std(null, ddof=1)
        better_fraction = mean(null < real)

    证据不足 → 返回 ``(None, None)``（**不抛异常、不返回 0**）:
        * ``len(null_samples) < 2``；
        * ``std(null, ddof=1)`` 为 0 或非有限；
        * ``real`` 非有限。

    :param real: 真实样本统计量。
    :param null_samples: 随机对照统计量序列。
    """
    arr = np.asarray(list(null_samples), dtype=float)
    if arr.size < 2:
        return None, None
    sd = float(arr.std(ddof=1))
    if not np.isfinite(sd) or sd == 0.0:
        return None, None
    if not np.isfinite(real):
        return None, None
    z = float((real - arr.mean()) / sd)
    better_fraction = float((arr < real).mean())
    return z, better_fraction


def aggregate_windows(per_window: list[dict]) -> dict:
    """汇总各窗口结果（**不自行计算夏普/IR**，只聚合调用方传入的值）。

    ``per_window`` 每项应含:
        * ``net_per_trade`` (float|None)：该窗 test 段单笔净收益（可 None = 无成交）；
        * ``sharpe`` (float|None)：由 ``analysis.metrics.compute_sharpe`` 产出；
        * ``ir`` (float|None)：由 ``analysis.metrics.compute_information_ratio`` 产出；
        * ``best_params`` (hashable|None)：该窗 train 段选中的参数标识。

    返回::

        {"n_windows", "oos_positive_fraction",
         "net_per_trade_mean"/"_median"/"_min"/"_max",
         "sharpe_median", "ir_median", "param_wins", "top_param"}

    空输入 → ``n_windows=0``，其余为 ``None``/``{}``（不抛异常）。
    """
    if not per_window:
        return {
            "n_windows": 0,
            "oos_positive_fraction": None,
            "net_per_trade_mean": None,
            "net_per_trade_median": None,
            "net_per_trade_min": None,
            "net_per_trade_max": None,
            "sharpe_median": None,
            "ir_median": None,
            "param_wins": {},
            "top_param": None,
        }

    npv = np.array([
        (w.get("net_per_trade") if w.get("net_per_trade") is not None else np.nan)
        for w in per_window
    ], dtype=float)
    finite = npv[np.isfinite(npv)]

    def _median(key: str) -> float | None:
        vals = [w.get(key) for w in per_window]
        vals = [float(v) for v in vals
                if v is not None and np.isfinite(np.asarray(v, dtype=float))]
        return float(np.median(vals)) if vals else None

    wins = Counter(w.get("best_params") for w in per_window
                   if w.get("best_params") is not None)
    top_param = None
    if wins:
        max_c = max(wins.values())
        top_param = min([k for k, c in wins.items() if c == max_c], key=_tie_key)

    return {
        "n_windows": len(per_window),
        "oos_positive_fraction": (float((finite > 0).mean()) if finite.size else None),
        "net_per_trade_mean": (float(finite.mean()) if finite.size else None),
        "net_per_trade_median": (float(np.median(finite)) if finite.size else None),
        "net_per_trade_min": (float(finite.min()) if finite.size else None),
        "net_per_trade_max": (float(finite.max()) if finite.size else None),
        "sharpe_median": _median("sharpe"),
        "ir_median": _median("ir"),
        "param_wins": dict(wins),
        "top_param": top_param,
    }


def window_rows(days: Sequence, span_start, span_end) -> tuple[int | None, int | None]:
    """返回 ``days`` 中落在闭区间 ``[span_start, span_end]`` 的行号范围 ``(lo, hi)``。

    无落在区间内的交易日 → ``(None, None)``。
    """
    lo = hi = None
    for i, d in enumerate(days):
        if span_start <= d <= span_end:
            if lo is None:
                lo = i
            hi = i
    return lo, hi


def mask_signals(signals, days: Sequence, span_start, span_end) -> np.ndarray:
    """把 ``signals`` 中 **信号日（= 买入挂单日）落在 ``[span_start, span_end]``** 的保留，
    其余置 False。

    这是 warmup 隔离的核心：即使信号 df 带了窗口前的 warmup 前缀，
    也只有窗内产生的信号会进入回测。
    """
    sig = np.asarray(signals, dtype=bool).copy()
    keep = np.array([(span_start <= d <= span_end) for d in days], dtype=bool)
    if keep.size != sig.size:
        raise ValueError(f"mask_signals: days 长度 {keep.size} 与 signals 长度 {sig.size} 不一致")
    sig[~keep] = False
    return sig


def trades_in_span(trades, span_start, span_end) -> pd.DataFrame:
    """只保留 ``buy_date`` 落在闭区间 ``[span_start, span_end]`` 内的成交。

    ``trades`` 为 ``backtest_daily`` 返回的 trades DataFrame（含 ``buy_date`` 列）。
    空/None → 返回空 DataFrame。
    """
    if trades is None or len(trades) == 0:
        return pd.DataFrame()
    bd = pd.to_datetime(trades["buy_date"])
    lo, hi = pd.Timestamp(span_start), pd.Timestamp(span_end)
    mask = (bd >= lo) & (bd <= hi)
    return trades.loc[mask.to_numpy()].reset_index(drop=True)
