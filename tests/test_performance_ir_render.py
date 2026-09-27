"""交付 A「用户可见层」守卫：断言 ``tabs.tab_performance.render()`` 真的把基准收益传给了
``compute_metrics``，且 IR 卡**在页面上**呈现正确（出数 / 显式 N/A），而不是只跑纯函数。

为什么需要它
------------
纯函数测试（``test_no_hardcoded_252.py`` 里的 ``_resolve_benchmark_returns`` / ``compute_metrics``）
**覆盖不到** ``render()`` 是否把 ``benchmark_returns=`` 真的传下去。实测把该实参删掉时，唯一变红的是
``test_wiring_audit_selfcheck.py`` 的 WA-3 旗舰测试——而它变红只因其内写死的行号已过期，属**偶然守卫**。
本文件用 ``AppTest`` 驱动真实 ``render()``，把它变成**有意、可见**的守卫。

🔴 不只断言「没抛异常」：本仓点名 ``len(at.exception)==0`` 是橡胶图章。故显式要求页面**真的渲染出
   metric**，并对「信息比率」卡的 value 做正/反断言。
"""
import os
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

_DRIVER = str(_ROOT / "tests" / "_apptest_performance_ir.py")


def _apptest():
    """构造驱动页 AppTest（streamlit.testing 不可用则精确 skip，**不静默 pass**）。"""
    try:
        from streamlit.testing.v1 import AppTest
    except Exception as e:  # streamlit 版本过低 / 无 testing 模块
        pytest.skip(f"streamlit.testing 不可用: {e}")
    return AppTest.from_file(_DRIVER)


def _ir_metric(at):
    """按 label 找「信息比率」metric；找不到返回 None。"""
    for m in at.metric:
        if getattr(m, "label", None) == "信息比率":
            return m
    return None


def test_ir_card_shows_value_when_benchmark_present(monkeypatch):
    """正例：含非退化 bm_equity → 页面渲染出「信息比率」卡且 value 非 N/A、可 float 解析。"""
    monkeypatch.setenv("PERF_IR_CASE", "ok")
    at = _apptest()
    at.run()

    assert len(at.exception) == 0, f"render() 抛异常: {at.exception}"
    # 🔴 必须真的渲染出内容（否则可能是把整段包在 if 里静默跳过 → 橡胶图章）
    assert len(at.metric) > 0, "页面未渲染任何 metric（疑似静默跳过）"

    m = _ir_metric(at)
    assert m is not None, "页面未渲染「信息比率」metric"
    assert m.value != "N/A", f"IR 卡为 N/A → benchmark_returns 未接通 render()（value={m.value!r}）"
    float(m.value)  # 必须可解析为数值（证明确是算出来的 IR）
    # 加严 1：基准名进入 help（证明 benchmark_name 有消费者）
    assert "沪深300" in (getattr(m, "help", "") or ""), (
        f"IR 卡 help 未带上基准名：{getattr(m, 'help', None)!r}")


def test_ir_card_na_with_explicit_reason(monkeypatch):
    """反例：bm_equity=None + benchmark_error → 卡为 N/A 且有**显式**原因 caption（非静默）。"""
    monkeypatch.setenv("PERF_IR_CASE", "err")
    at = _apptest()
    at.run()

    assert len(at.exception) == 0, f"render() 抛异常: {at.exception}"
    assert len(at.metric) > 0, "页面未渲染任何 metric（疑似静默跳过）"

    m = _ir_metric(at)
    assert m is not None, "页面未渲染「信息比率」metric"
    assert m.value == "N/A", f"基准缺失时 IR 卡应为 N/A，实际 {m.value!r}"

    captions = " ".join(c.value for c in at.caption)
    assert "指数取数超时" in captions, (
        f"未渲染显式不可用原因（静默 N/A）：captions={captions!r}")
    # 加严 1：caption 也带基准名
    assert "沪深300" in captions, f"不可用 caption 未带基准名：{captions!r}"
