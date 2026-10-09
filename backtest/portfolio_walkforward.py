"""
组合层 walk-forward —— **纯统计层（零 DB 依赖、零 I/O）**。

为什么需要它
------------
`backtest/walk_forward.py` 的切窗/限窗/置换检验是「逐股回测」时代的产物：
它评估的是**单只股票**在 test 段的成交。但本仓唯一的决策口径是**组合层**
（`tools/portfolio_backtest.py`：全市场打分取前 N、等权 `slots` 个仓位），
其中「选股 alpha」只能靠 `random_mode="universe"`（对照组买**同数量的全市场
随机股**）来测 —— 这是唯一合法的对照口径。

本模块把「组合层逐窗超额」做成可单测的纯函数：真实 trades 与 N 个 universe
对照 trades 在**同一 test 区间**内各算笔均，超额 = 真实笔均 − 对照笔均；显著性
沿用 `permutation_z`（``z=(real−mean(null))/std(null, ddof=1)``）。

关键设计约束（改动前必读）
--------------------------
* **限窗口径与 `backtest/walk_forward.trades_in_span` 完全一致**：按 `buy_date`
  落在闭区间内筛选 —— 区间外的成交（含 train / warmup 段）绝不计入 test 业绩。
* **不做二次回测**：`run_portfolio(split_date=None)` 一次运行即拿到全样本 trades，
  本模块只在**内存**里按窗口切分，不触碰 DB、不重跑回测。
* **分母/口径与 `permutation_z` 一致**（std 用 ddof=1）；证据不足一律 `None`，
  **不抛异常、不返回 0**。
* 只依赖 `ret` / `buy_date` 两列，便于 CLI 以最小体量增量落盘与续跑。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from backtest.walk_forward import permutation_z, trades_in_span

__all__ = [
    "aggregate_excess",
    "excess_row",
    "format_excess_table",
    "window_excess_table",
]


def _avg_ret(trades) -> float | None:
    """``trades`` 的 ``ret`` 列均值（跳过非有限值）；无有效样本 → ``None``。"""
    if trades is None or len(trades) == 0:
        return None
    if "ret" not in getattr(trades, "columns", ()):
        return None
    vals = pd.to_numeric(trades["ret"], errors="coerce").to_numpy(dtype=float)
    vals = vals[np.isfinite(vals)]
    if vals.size == 0:
        return None
    return float(vals.mean())


def excess_row(real_trades, ctrl_trades_list, span_start, span_end,
               min_trades: int = 20) -> dict:
    """对单个区间算「真实笔均 − 对照笔均」及其置换显著性。

    真实/对照的成交都先用 ``trades_in_span`` 按 **`buy_date`** 限窗到闭区间
    ``[span_start, span_end]``（区间外成交不计入）。

    返回::

        {"span_start", "span_end",
         "n_real",      # 区间内真实成交笔数
         "n_ctrl_avg",  # 贡献了有效笔均的对照运行数（= null 样本数）
         "real_avg",    # 真实笔均（无成交 → None）
         "ctrl_mean",   # 对照笔均的均值（无对照 → None）
         "ctrl_std",    # 对照笔均的标准差（ddof=1；样本 < 2 → None）
         "excess",      # real_avg − ctrl_mean（样本不足/无对照 → None）
         "z",           # permutation_z(real_avg, 对照笔均) 的 z（证据不足 → None）
         "better"}      # 对照笔均严格低于真实的比例（证据不足 → None）

    ``n_real < min_trades`` 时 ``excess`` / ``z`` / ``better`` 一律 ``None``
    （但保留 ``n_real`` 与已算出的 ``real_avg``）。空 DataFrame、单笔、零对照、
    ``None`` 输入均不抛异常。
    """
    real_w = trades_in_span(real_trades, span_start, span_end)
    n_real = len(real_w)
    real_avg = _avg_ret(real_w)

    nulls: list[float] = []
    for c in (ctrl_trades_list or []):
        cw = trades_in_span(c, span_start, span_end)
        a = _avg_ret(cw)
        if a is not None:
            nulls.append(float(a))
    n_ctrl_avg = len(nulls)
    ctrl_mean = float(np.mean(nulls)) if nulls else None
    ctrl_std = float(np.std(nulls, ddof=1)) if len(nulls) >= 2 else None

    row = {
        "span_start": span_start,
        "span_end": span_end,
        "n_real": n_real,
        "n_ctrl_avg": n_ctrl_avg,
        "real_avg": real_avg,
        "ctrl_mean": ctrl_mean,
        "ctrl_std": ctrl_std,
        "excess": None,
        "z": None,
        "better": None,
    }

    if real_avg is None or n_real < min_trades:
        return row

    if ctrl_mean is not None:
        row["excess"] = float(real_avg - ctrl_mean)
    z, better = permutation_z(real_avg, nulls)
    row["z"] = z
    row["better"] = better
    return row


def window_excess_table(real_trades, ctrl_trades_list, windows,
                        min_trades: int = 20) -> list[dict]:
    """对 ``make_windows(...)`` 的每个窗口，在 **test 区间**上生成一行超额。

    行数恒等于 ``len(windows)``（样本不足的窗口也保留一行，其 ``excess`` 为 ``None``）。
    每行在 ``excess_row`` 的字段之外多一个 ``"index"``（窗口序号）。
    """
    rows: list[dict] = []
    for w in (windows or []):
        row = excess_row(real_trades, ctrl_trades_list,
                         w["test_start"], w["test_end"], min_trades=min_trades)
        row["index"] = w.get("index")
        rows.append(row)
    return rows


def aggregate_excess(rows) -> dict:
    """跨窗口汇总。

    返回::

        {"n_windows",       # 窗口数（含无结论的窗口）
         "n_pos",           # 超额 > 0 的窗口数（只看有结论的窗口）
         "mean_excess", "median_excess", "min_excess", "max_excess",
         "excess_list"}     # 各窗口 excess（None 原样保留）

    空输入 → ``n_windows=0``，其余为 ``None`` / ``0`` / ``[]``（不抛异常）。
    """
    if not rows:
        return {
            "n_windows": 0,
            "n_pos": 0,
            "mean_excess": None,
            "median_excess": None,
            "min_excess": None,
            "max_excess": None,
            "excess_list": [],
        }

    excess_list: list = []
    finite: list[float] = []
    for r in rows:
        v = r.get("excess")
        if v is None or not np.isfinite(np.asarray(v, dtype=float)):
            excess_list.append(None)
            continue
        v = float(v)
        excess_list.append(v)
        finite.append(v)

    return {
        "n_windows": len(rows),
        "n_pos": int(sum(1 for v in finite if v > 0)),
        "mean_excess": float(np.mean(finite)) if finite else None,
        "median_excess": float(np.median(finite)) if finite else None,
        "min_excess": float(min(finite)) if finite else None,
        "max_excess": float(max(finite)) if finite else None,
        "excess_list": excess_list,
    }


def _fmt_pct(v) -> str:
    if v is None or not np.isfinite(np.asarray(v, dtype=float)):
        return "n/a"
    return f"{float(v) * 100:+.4f}%"


def _fmt_z(v) -> str:
    if v is None or not np.isfinite(np.asarray(v, dtype=float)):
        return "n/a"
    return f"{float(v):+.2f}"


def format_excess_table(rows, agg) -> str:
    """生成可读的逐窗超额文本表 + 汇总（供 CLI 打印）。

    只做格式化，**不硬编码任何数值**；``None`` 一律显示 ``n/a``。
    """
    lines: list[str] = []
    lines.append("=" * 104)
    lines.append("组合层 walk-forward —— 逐窗超额（真实 vs universe 随机对照）")
    lines.append("=" * 104)
    head = (f"{'#':>3}  {'test 段':<25}  {'真实笔均':>11}  {'对照笔均':>11}  "
            f"{'对照std':>10}  {'超额':>11}  {'z':>7}  {'方向':>8}  {'真实笔数':>8}")
    lines.append(head)
    lines.append("-" * len(head))

    for r in rows:
        idx = r.get("index")
        idx_s = f"{idx:>3}" if idx is not None else "  -"
        span = f"{r.get('span_start')}~{r.get('span_end')}"
        n_ctrl = r.get("n_ctrl_avg") or 0
        better = r.get("better")
        direction = "n/a"
        if better is not None and n_ctrl:
            direction = f"{round(float(better) * n_ctrl)}/{n_ctrl}"
        lines.append(
            f"{idx_s}  {span:<25}  {_fmt_pct(r.get('real_avg')):>11}  "
            f"{_fmt_pct(r.get('ctrl_mean')):>11}  {_fmt_pct(r.get('ctrl_std')):>10}  "
            f"{_fmt_pct(r.get('excess')):>11}  {_fmt_z(r.get('z')):>7}  "
            f"{direction:>8}  {r.get('n_real', 0):>8}"
        )

    lines.append("")
    lines.append("--- 汇总 ---")
    lines.append(f"  窗口数            : {agg.get('n_windows')}")
    n_win = agg.get("n_windows") or 0
    lines.append(f"  超额为正窗口数    : {agg.get('n_pos')} / {n_win}")
    for key, label in (("mean_excess", "超额 均值"),
                       ("median_excess", "超额 中位"),
                       ("min_excess", "超额 最小"),
                       ("max_excess", "超额 最大")):
        lines.append(f"  {label:<17}: {_fmt_pct(agg.get(key))}")
    lines.append(f"  逐窗超额列表      : {[_fmt_pct(v) for v in agg.get('excess_list', [])]}")
    return "\n".join(lines)
