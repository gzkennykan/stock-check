"""AppTest 驱动页：**离线**预置 session_state，真实调用 ``tabs.tab_performance.render()``。

不连 DuckDB、不联网：权益曲线与基准序列全部在驱动页内部造好并塞进 ``session_state``。
用环境变量 ``PERF_IR_CASE`` 选择用例（照抄 ``_apptest_screener_score_page.py`` 的 SCREEN_MODE 约定）：
    - ``ok``  ：``bm_equity`` 与 ``equity_curve`` 日期重合且非退化 → IR 应出数（非 N/A）
    - ``err`` ：``bm_equity=None`` + ``benchmark_error="指数取数超时"`` → IR 为 N/A 且显式提示原因
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import numpy as np
import pandas as pd
import streamlit as st

import tabs.tab_performance as tp

_case = os.environ.get("PERF_IR_CASE", "ok")

# ── 造一份非退化的权益曲线（DatetimeIndex，>=5 点）──
_rng = np.random.default_rng(20260927)
_n = 60
_idx = pd.bdate_range("2022-01-03", periods=_n)
_equity = pd.Series(
    1.0e6 * np.cumprod(1.0 + _rng.normal(0.0006, 0.012, _n)), index=_idx, dtype=float)
# 基准：与策略权益**同一 index**（日期重合）
_bm_equity = pd.Series(
    1.0e6 * np.cumprod(1.0 + _rng.normal(0.0003, 0.010, _n)), index=_idx, dtype=float)

_base_result = {
    "equity_curve": _equity,
    "trades": [],
    "symbol": "600000",
    "strategy": "IR 渲染守卫",
    "date_range": "2022-01-03 ~ 2022-03-25",
    "benchmark": "000300",
    "benchmark_name": "沪深300",
}

st.session_state["perf_source"] = "📈 最近一次回测结果"

if _case == "ok":
    st.session_state["_last_backtest_result"] = {
        **_base_result, "bm_equity": _bm_equity, "benchmark_error": None}
elif _case == "err":
    st.session_state["_last_backtest_result"] = {
        **_base_result, "bm_equity": None, "benchmark_error": "指数取数超时"}
else:  # pragma: no cover - 防御性
    raise ValueError(f"未知 PERF_IR_CASE={_case!r}")

tp.render()
