"""绩效指标回归测试 —— 月度正收益比例（缺陷 F-C）。

背景（既有缺陷）：``compute_metrics`` 曾用 ``monthly["return"] > 0`` 统计正收益月数，
但 ``_compute_monthly_returns`` 返回的是 year × month 透视表，列名为
``['N月', ..., '年度收益%']``，**没有 'return' 列** → 任何跨越 ≥2 个月末的真实回测
都 ``KeyError: 'return'`` 崩溃（``tabs/tab_performance.py`` 首屏即崩）。

修复把统计改成由一个**扁平的月末收益序列** ``_monthly_return_series`` 派生，透视表也由它
派生（同源）。本测试既钉死 n_months_positive 的**语义**，也固化透视表的**列名契约**。
"""
import os
import sys

import numpy as np
import pandas as pd
import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from data.performance import (  # noqa: E402
    compute_metrics,
    _compute_monthly_returns,
    _monthly_return_series,
)


def _eq_month_end(navs: list[float]) -> pd.Series:
    """构造「每月末一个观测点」的 equity（index = 各月末）。"""
    idx = pd.date_range("2022-01-01", periods=len(navs), freq="ME")
    return pd.Series(navs, index=idx, dtype=float)


def _eq_daily(n: int, seed: int = 1) -> pd.Series:
    """构造 n 个交易日的 equity（跨多月）。"""
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2022-01-03", periods=n)
    vals = 100.0 * np.cumprod(1.0 + rng.normal(0.0005, 0.01, n))
    return pd.Series(vals, index=idx, dtype=float)


# ────────────────────────── 语义护栏 ──────────────────────────

def test_n_months_positive_semantics_2pos_1neg():
    """月末净值 [100,110,105,108] → 月收益 +10% / -4.55% / +2.86% → 恰好 2 正 1 负。"""
    eq = _eq_month_end([100.0, 110.0, 105.0, 108.0])
    metrics = compute_metrics(eq)
    assert metrics["n_months_positive"] == 2


def test_monthly_return_series_is_flat_and_correct():
    """助手 _monthly_return_series 返回 3 个扁平月末收益，符号正确。"""
    eq = _eq_month_end([100.0, 110.0, 105.0, 108.0])
    s = _monthly_return_series(eq)
    assert len(s) == 3
    assert int((s > 0).sum()) == 2
    assert s.iloc[0] == pytest.approx(10.0, abs=1e-6)
    assert s.iloc[1] == pytest.approx(-4.5455, abs=1e-3)
    assert s.iloc[2] == pytest.approx(2.8571, abs=1e-3)


# ────────────────────────── 崩溃回归（F-C 核心） ──────────────────────────

def test_multi_month_equity_does_not_crash():
    """跨 ≥2 个月末的 equity（约 260 交易日）不得再抛 KeyError。"""
    eq = _eq_daily(260)
    metrics = compute_metrics(eq)          # 修复前此处 KeyError: 'return'
    assert isinstance(metrics["n_months_positive"], int)
    assert metrics["n_months_positive"] >= 0


def test_less_than_two_month_ends_returns_zero():
    """单月内（<2 个月末）→ n_months_positive == 0 且不崩。"""
    idx = pd.bdate_range("2022-01-03", periods=10)
    eq = pd.Series(np.linspace(100.0, 109.0, 10), index=idx, dtype=float)
    metrics = compute_metrics(eq)
    assert metrics["n_months_positive"] == 0


# ────────────────────────── 列名契约防回退 ──────────────────────────

def test_monthly_pivot_column_contract():
    """_compute_monthly_returns 列形如 'N月' + '年度收益%'，且**不含 'return'**。

    固化 bug 的形状：任何再写回 ``monthly["return"]`` 的改动都会撞上本契约。
    用跨 2022/2023 的错位月份制造缺口，顺带验证缺失月份填 '—'。
    """
    idx = pd.to_datetime(["2022-11-30", "2022-12-31", "2023-04-30", "2023-05-31"])
    eq = pd.Series([100.0, 110.0, 120.0, 130.0], index=idx, dtype=float)
    pivot = _compute_monthly_returns(eq)
    cols = list(pivot.columns)
    assert "年度收益%" in cols, f"缺年度汇总列: {cols}"
    assert "return" not in cols, f"透视表不应含 'return' 列: {cols}"
    month_cols = [c for c in cols if c != "年度收益%"]
    assert month_cols and all(c.endswith("月") for c in month_cols), cols
    # 错位年份 → 存在缺失月份，应以 '—' 填充
    assert (pivot[["4月", "12月"]].values == "—").any(), pivot


def test_compute_metrics_uses_flat_series_not_pivot():
    """正收益月数与扁平序列直接统计一致（证明走的是同源助手）。"""
    eq = _eq_month_end([100.0, 110.0, 105.0, 108.0])
    expected = int((_monthly_return_series(eq) > 0).sum())
    assert compute_metrics(eq)["n_months_positive"] == expected == 2
