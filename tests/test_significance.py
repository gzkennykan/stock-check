# -*- coding: utf-8 -*-
"""口径加固守卫：``analysis/significance.py`` 是置换检验 z 的唯一事实来源。

三类对照（``stock_timing`` / ``score_rank`` / ``universe``）测三件不同的事，
只有 ``universe`` 能用于「选股 alpha」决策；其余一律不得裸引 z。
本测试文件**只读源码与纯常量，不触碰任何生产库**。

🔴 证伪力映射（把实现改坏，下列断言必变红）
------------------------------------------------
* ``control_label`` 未知 mode 改成返回 ``""``/默认值（不再抛异常）
    → ``test_control_label_unknown_mode_raises`` 变红。
* ``CANONICAL_ALPHA`` 里 ``z`` / ``per_trade`` / ``cost_multiple`` 被悄悄改
    → ``test_canonical_alpha_pinned`` 变红。
* ``DECISION_MODE`` 被改成非 ``universe``
    → ``test_decision_mode_is_universe`` 变红。
* ``format_z_line`` 不再附口径标签（只输出裸 ``z=``）
    → ``test_format_z_line_includes_label_and_value`` 变红；
      未知 mode 不再抛异常 → ``test_control_label_unknown_mode_raises`` 变红。
* ``tools/gen_daily_orders.py`` 的文案改回「选股无 alpha」（旧误读）
    → ``test_p0_no_longer_claims_no_alpha``、``test_p0_disclaimer_renders_correct_claim`` 变红。
* 四个工具删掉 ``format_z_line`` 调用（z 又变成裸引）
    → ``test_tools_route_z_through_formatter`` 变红。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from analysis import significance as S  # noqa: E402


# ── control_label ────────────────────────────────────────────────

@pytest.mark.parametrize("mode", ["stock_timing", "score_rank", "universe"])
def test_control_label_known_modes(mode):
    label = S.control_label(mode)
    assert isinstance(label, str) and label
    assert mode in label                       # 标签里带回 mode 名，便于溯源


def test_control_label_unknown_mode_raises():
    """证伪点：若未知 mode 被静默降级为默认值/空串，此断言变红。"""
    with pytest.raises(S.UnknownControlMode):
        S.control_label("definitely-not-a-mode")
    # 未知 mode 也必须让 format_z_line 抛异常（绝不产出裸 z）
    with pytest.raises(S.UnknownControlMode):
        S.format_z_line("nope", 1.0)


def test_control_modes_cover_exactly_three():
    assert set(S.CONTROL_MODES) == {"stock_timing", "score_rank", "universe"}


# ── format_z_line ────────────────────────────────────────────────

def test_format_z_line_includes_label_and_value():
    line = S.format_z_line("universe", 2.48, "8/8")
    assert "z=+2.48" in line
    assert S.control_label("universe") in line      # 口径标签必须在场
    assert "8/8" in line


def test_format_z_line_better_none_degrades():
    """better=None → 省略百分位，但标签与数值仍在。"""
    line = S.format_z_line("stock_timing", 19.68)
    assert "z=+19.68" in line
    assert S.control_label("stock_timing") in line
    assert "（" not in line                          # 无百分位括号


def test_format_z_line_better_with_total():
    line = S.format_z_line("stock_timing", 19.68, 8, 8)
    assert "（8/8）" in line


def test_format_z_line_nan_degrades():
    line = S.format_z_line("universe", float("nan"))
    assert "z=n/a" in line
    assert S.control_label("universe") in line


# ── 权威常量（钉死，防被偷偷改） ──────────────────────────────────

def test_decision_mode_is_universe():
    assert S.DECISION_MODE == "universe"


def test_canonical_alpha_pinned():
    a = S.CANONICAL_ALPHA
    assert a["z"] == 2.48
    assert a["per_trade"] == 0.000818
    assert a["cost_multiple"] == 3.8
    assert a["better"] == "8/8"
    assert a["round_trip_cost"] == 0.00312


def test_decision_banner_carries_values_and_source():
    b = S.decision_banner()
    assert "universe" in b
    assert "0.0818" in b                            # per_trade*100
    assert "0.312" in b                             # round_trip_cost*100
    assert "3.8" in b
    assert S.CANONICAL_ALPHA["source"] in b


# ── P0：下单工具不再断言「选股无 alpha」 ──────────────────────────

def test_p0_no_longer_claims_no_alpha():
    """最直接的证伪：源码里不得再出现旧误读文案。"""
    src = (_ROOT / "tools" / "gen_daily_orders.py").read_text(encoding="utf-8")
    assert "选股无 alpha" not in src
    assert "significance" in src                    # 数字改由口径模块提供


def test_p0_disclaimer_renders_correct_claim():
    """行为级：渲染出的提示含正确口径关键词，且不再说「无 alpha」。"""
    from tools.gen_daily_orders import ranking_disclaimer

    msg = ranking_disclaimer()
    assert "选股无 alpha" not in msg
    assert "alpha 真实" in msg and "极薄" in msg
    assert "排序仅用于截断" in msg                   # 保留原意
    # 数字确实来自 CANONICAL_ALPHA / DECISION_MODE，未硬编码
    assert S.DECISION_MODE in msg
    assert f"{S.CANONICAL_ALPHA['z']:+.2f}" in msg


# ── 四个工具：打印 z 的行必须经 format_z_line ─────────────────────

@pytest.mark.parametrize("rel", [
    "tools/run_daily_backtest.py",
    "tools/alpha_screen.py",
    "tools/run_minute_backtest.py",
    "tools/portfolio_backtest.py",
])
def test_tools_route_z_through_formatter(rel):
    """证伪点：删掉 format_z_line 调用 → 变红。"""
    src = (_ROOT / rel).read_text(encoding="utf-8")
    assert "format_z_line" in src
    assert "decision_banner" in src
