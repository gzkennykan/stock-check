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
* ``ui/components.py`` 的裁定卡自带硬编码数字 / 不再调用 ``decision_card()``
    → ``test_ui_card_renders_from_source_of_truth`` 变红。
* 两个「验证」页删掉 ``significance_card()`` 调用
    → ``test_validation_pages_render_significance_card`` 变红。
* ``decision_card()`` 与 ``decision_banner()`` 各写一套文案
    → ``test_decision_banner_derives_from_card`` 变红。
* ``significance_card()`` 少渲染要点（如改成 ``points[:1]``）或丢掉 theme token 色
    → ``test_significance_card_renders_all_points_with_theme_tokens`` 变红。
    该例是**唯一**真正走渲染路径的守卫：其余源码级断言只证明「代码里出现了这些
    名字」，证不到「渲染出来确实是那三段话 + 主题色」。
* 在裁定卡之前插入 ``return`` / ``st.stop()``（卡片运行时不可见）
    → ``test_no_early_exit_before_significance_card`` 变红。
    ⚠️ 该例是**独立验证者实测出缺口后补的**：在此之前 4 条守卫对
    「卡前 ``if True: return``」**全绿** —— 字符串下标断言够不着运行时可达性。

* （2026-10-09 稳健性）删掉 ``CANONICAL_ALPHA["top_n"]`` / ``["stability"]``
    → ``test_canonical_alpha_has_top_n_and_stability`` 变红；
    删掉 ``stability["drift"]``（漂移归因）或改回「regime 依赖 / 择时开关」说法
    → ``test_canonical_alpha_records_drift_attribution`` 变红；
    裁定卡**任一**要点里出现硬编码数字（不可溯源）
    → ``test_decision_card_points_have_no_hardcoded_numbers`` 变红；
    裁定卡上限被收到 ``points[:4]``（截掉第 5 条「漂移归因」）
    → ``test_significance_card_renders_all_points_with_theme_tokens`` 变红；
    ``decision_card()`` 卡前插 early ``return``（稳健性 / 归因要点永不生成）
    → ``test_decision_card_stability_clause_reachable`` 变红。

残留清理守卫（2026-10-07 第二轮）—— 把上一轮漏标的裸 z / 错名改坏即变红
--------------------------------------------------------------------
* ``tools/diag_market_regime.py`` 把 regime 差值改回「选股 alpha」/「真 alpha」/「选股有效」
    → ``test_diag_market_regime_no_selection_alpha_misnomer`` 变红。
* ``tools/walk_forward.py`` 把 alpha/z 改回硬编码 ``0.0818``/``2.48``
    → ``test_walk_forward_no_hardcoded_alpha`` 变红。
* 其余各文件（cost_sensitivity / check_fill_time / gen_daily_orders docstring /
  alpha_screen / daily_pullback / 两份文档）删掉口径标注 → 对应 ``test_*`` 变红。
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


# ── 残留清理（第二轮）：把上一轮漏标的裸 z / 错名钉死 ───────────────

def _read(rel: str) -> str:
    return (_ROOT / rel).read_text(encoding="utf-8")


def test_diag_market_regime_no_selection_alpha_misnomer():
    """regime 差值曾被叫「选股 alpha」，z=5.8 被叫「真 alpha / 选股有效」。

    证伪点：把差值命名改回「选股 alpha」（或把 z=5.8 说成选股）→ 变红。
    """
    src = _read("tools/diag_market_regime.py")
    # 旧错名（regime 差值 = 选股 alpha）一律不得再出现
    assert "差值 = 该状态下的选股 alpha" not in src
    assert "选股alpha" not in src                      # 表头旧写法
    assert "选股 alpha 为正的市场状态" not in src
    # z=5.8（stock_timing）不得再说成「真 alpha / 选股有效」
    assert "真 alpha" not in src
    assert "选股有效" not in src
    # 新口径措辞在场
    assert "信号股超额" in src
    assert "stock_timing" in src
    assert "非置换" in src                              # 明确「非置换对照」


def test_cost_sensitivity_no_selection_alpha_misnomer():
    """那句数字属 stock_timing 口径，不得叫「选股 alpha」。"""
    src = _read("tools/cost_sensitivity.py")
    assert "选股 alpha 本身也不够" not in src
    assert "个股择时口径" in src
    assert "stock_timing" in src


def test_check_fill_time_states_conventions():
    """「面板诊断 vs 置换检验」的矛盾 —— 两处各自口径必须写明。"""
    src = _read("tools/check_fill_time.py")
    assert "面板诊断说负 alpha" not in src
    assert "stock_timing" in src
    assert "非置换" in src


def test_gen_daily_orders_docstring_has_score_rank_label():
    """模块 docstring 的「排序无 alpha」是 score_rank 结论，须带口径 + 指向 universe。"""
    src = _read("tools/gen_daily_orders.py")
    assert "score_rank" in src
    assert "universe" in src
    assert "CONTROL_MODES" in src


def test_alpha_screen_thresholds_are_mode_qualified():
    """z>3 / |z|<2 阈值只在 stock_timing 口径下解读；决策以 universe 为准。"""
    src = _read("tools/alpha_screen.py")
    assert "z > 3 才算真信号；z 在 [-2, 2] 之间等价于随机。" not in src
    assert "按 z 分数排序（判据：z>3 有真信号；|z|<2 等价于随机）" not in src
    assert "stock_timing" in src
    assert "z > 3 的信号（stock_timing 口径）" in src       # 打印行也带口径


def test_daily_pullback_z_minus_117_marked_stock_timing():
    """证伪放量上涨那一版的 z=−1.17 必须标 stock_timing 口径。"""
    src = _read("strategies/daily_pullback.py")
    assert "置换检验：随机 +0.7998%" not in src
    assert "置换检验（**stock_timing**" in src


def test_runbook_alpha_has_convention_and_source():
    """runbook 的 +0.08%/笔 必须标 universe 口径并给出权威出处。"""
    src = _read("docs/fund_flow_backfill_runbook.md")
    assert "信号 alpha 约 +0.08%/笔" not in src
    assert "universe 口径" in src
    assert "backtest/_portfolio_conclusion.md:36,80-86" in src


def test_order_doc_filter_z_marked():
    """下单说明里市场过滤的 z 必须补口径标注状态 + 出处。"""
    src = _read("下单计划使用说明.md")
    assert "z 都不过关，z 过关的配置都亏钱" in src          # 结论保留
    assert "score_rank" in src                              # 口径已命名（不再是裸 z）
    assert "此为推断" in src                                # 且显式标注是推断，不是确证
    assert "backtest/_portfolio_conclusion.md:68-76" in src


def test_order_doc_ranking_not_misread_as_selection_alpha():
    """证伪点：排序结论必须标 score_rank，且与 universe 选股 alpha 显式区分。

    旧文案「实测选股没有排序 alpha」把 score_rank 结论写成了「选股」措辞，
    正是 `_portfolio_conclusion.md:8-20` 自我更正的那个误读。
    """
    src = _read("下单计划使用说明.md")
    assert "实测选股没有排序 alpha" not in src
    assert "score_rank 口径" in src
    assert "universe 口径" in src


def test_daily_pullback_no_selection_alpha_overreach():
    """证伪点：负 z 属 stock_timing 口径，不得据此断言「选股条件本身是负 alpha」。"""
    src = _read("strategies/daily_pullback.py")
    assert "选股条件本身是**负 alpha**" not in src
    assert "口径越界" in src


def test_walk_forward_no_hardcoded_alpha():
    """证伪点：alpha/z 改回硬编码字面量 → 变红。"""
    src = _read("tools/walk_forward.py")
    assert "0.0818" not in src
    assert "2.48" not in src
    assert "analysis.significance" in src                   # 数字由唯一事实来源提供


# ── UI 裁定卡：渲染层单向依赖口径唯一事实来源 ─────────────────────

def test_decision_card_pins_values_and_modes():
    """证伪点：裁定卡文案丢掉权威数字/口径名 → 变红。"""
    verdict, points = S.decision_card()
    assert isinstance(verdict, str) and verdict
    assert isinstance(points, list) and 1 <= len(points) <= 5   # conclusion_card 渲染前 5 条
    blob = verdict + "\n" + "\n".join(points)
    assert S.DECISION_MODE in blob
    assert f"{S.CANONICAL_ALPHA['per_trade'] * 100:+.4f}%" in blob
    assert f"z={S.CANONICAL_ALPHA['z']:+.2f}" in blob
    assert f"{S.CANONICAL_ALPHA['cost_multiple']} 倍" in blob
    assert S.CANONICAL_ALPHA["source"] in blob
    assert "选股无 alpha" in blob          # 显式点出历史误读
    assert "score_rank" in blob


def test_decision_banner_derives_from_card():
    """证伪点：banner 与 card 各写一套 → 措辞漂移，此断言变红。"""
    verdict, _ = S.decision_card()
    assert S.decision_banner().startswith(verdict)


def test_ui_card_renders_from_source_of_truth():
    """证伪点：UI 卡片自带硬编码数字 / 不再走 decision_card → 变红。"""
    src = _read("ui/components.py")
    assert "def significance_card" in src
    assert "decision_card" in src
    assert "conclusion_card(" in src
    for literal in ("0.0818", "2.48", "0.312", "3.8"):
        assert literal not in src, f"ui/components.py 不得硬编码 {literal}"


@pytest.mark.parametrize("rel,anchor", [
    ("tabs/tab_signal_validation.py", 'st.title("📊 信号后验证")'),
    ("tabs/tab_strategy_templates.py", 'st.title("📡 策略模板 & 历史验证")'),
])
def test_validation_pages_render_significance_card(rel, anchor):
    """证伪点：把裁定卡从验证页删掉 → 变红。"""
    src = _read(rel)
    assert anchor in src
    # 必须存在「调用」（带括号），import 行不算
    assert src.index("significance_card()") > src.index(anchor)


def test_significance_card_renders_all_points_with_theme_tokens(monkeypatch):
    """行为级（唯一走渲染路径的守卫）：把 st.markdown 拦下来看真实产物。

    源码级断言只能证明「文件里出现了 significance_card」，证不到「渲染出来
    确实是 verdict + 全部 5 条要点 + 主题 token 描边」。故此处真跑一次
    ``significance_card()``，并检查：
      - 只产出 1 个 markdown 块，且开 unsafe_allow_html；
      - verdict 与 5 条要点**逐条**都在（防 ``points[:1]`` 这类静默截断）；
      - 描边色 = ``ui.theme.WARN``（防有人改成硬编码色值）。
    """
    import ui.components as uic
    from ui.theme import WARN

    captured: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        uic.st, "markdown", lambda body, **kw: captured.append((body, kw))
    )

    uic.significance_card()

    assert len(captured) == 1, f"应只渲染 1 个 markdown 块，实际 {len(captured)}"
    body, kw = captured[0]
    assert kw.get("unsafe_allow_html") is True

    verdict, points = S.decision_card()
    assert len(points) == 5                       # conclusion_card 渲染前 5 条
    assert verdict in body
    for p in points:
        assert p in body, f"要点被漏渲：{p}"
    assert WARN in body                           # tone="warn" 的色来自 theme token
    assert "决策口径裁定" in body                  # 默认标题


@pytest.mark.parametrize("rel", [
    "tabs/tab_signal_validation.py",
    "tabs/tab_strategy_templates.py",
])
def test_no_early_exit_before_significance_card(rel):
    """证伪点：在卡之前插入 ``return`` / ``st.stop()`` → 变红。

    🔴 为什么必须用 AST：``test_validation_pages_render_significance_card`` 是
    **纯字符串下标**断言，只比文本先后，完全够不着「函数还没走到卡片就 return 了」
    这种回归 —— 独立验证者实测：在 ``render()`` 里卡前插一句 ``if True: return``，
    当时 4 条守卫**全绿**。

    此处取 ``render()`` 的**顶层语句序列**，断言卡片调用之前不存在任何
    ``Return`` / ``Raise`` / ``st.stop()``（任一都会让卡片在某些路径下永不渲染）。
    用 ``ast.walk`` 递归，故嵌套在 ``if`` 里的 ``return`` 同样能被抓到。
    """
    import ast

    tree = ast.parse(_read(rel))
    fn = next((n for n in tree.body
               if isinstance(n, ast.FunctionDef) and n.name == "render"), None)
    assert fn is not None, f"{rel}: 未找到 render()"

    def _is_card_call(node) -> bool:
        return (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name)
                and node.value.func.id == "significance_card")

    idx = next((i for i, s in enumerate(fn.body) if _is_card_call(s)), None)
    assert idx is not None, f"{rel}: render() 顶层未调用 significance_card()"

    for stmt in fn.body[:idx]:
        for sub in ast.walk(stmt):
            assert not isinstance(sub, (ast.Return, ast.Raise)), (
                f"{rel}: 裁定卡之前存在 {type(sub).__name__} → 卡片可能不可见")
            assert not (isinstance(sub, ast.Call)
                        and isinstance(sub.func, ast.Attribute)
                        and sub.func.attr == "stop"), (
                f"{rel}: 裁定卡之前存在 st.stop() → 卡片可能不可见")


# ── 稳健性事实（2026-10-09）：CANONICAL_ALPHA 补记 top_n / stability ──

def test_canonical_alpha_has_top_n_and_stability():
    """证伪点：删掉 ``top_n`` 或 ``stability`` → 变红。

    ``top_n`` 是一阶敏感参数，此前漏记直接导致结论复现不出来（见
    ``_portfolio_conclusion.md`` 顶部注）；``stability`` 承载本轮新查出的
    显著性不稳健事实，是裁定卡稳健性文案的唯一数字来源。
    """
    a = S.CANONICAL_ALPHA
    assert a["top_n"] == 500
    assert "stability" in a
    st = a["stability"]
    for key in (
        "windows", "window_len", "positive_windows", "binomial_p_one_sided",
        "loo_z_min", "loo_z_max", "drop_window", "drop_window_z",
        "early_excess", "late_excess", "trend_corr", "market_corr",
        "best_split_p", "source",
    ):
        assert key in st, f"stability 缺键 {key}"
    assert st["windows"] == 15 and st["window_len"] == 63
    assert st["positive_windows"] == "9/15"
    assert st["binomial_p_one_sided"] == 0.3036
    assert st["loo_z_min"] == -0.41 and st["loo_z_max"] == 4.31
    assert st["early_excess"] == -0.003025 and st["late_excess"] == 0.004218
    assert st["market_corr"] == -0.170 and st["trend_corr"] == 0.695
    assert st["best_split_p"] == 0.0399
    assert "walk_forward_portfolio.py" in st["source"]


def test_canonical_alpha_records_drift_attribution():
    """证伪点：删掉 ``stability['drift']`` 或改回「regime 依赖 / 择时开关」说法 → 变红。

    2026-10-09 实测结论：漂移**不在**宇宙构造 / 流动性前视 / 组合引擎，
    而在**信号自身的原始前瞻收益**上 —— 纯数据层（绕开整个组合引擎，只算
    「信号股 N 日前瞻收益 − 当日全市场等权均值」）复现出同一符号序列。
    本字典是裁定卡「漂移归因」要点的**唯一数字来源**，必须钉死。
    """
    st = S.CANONICAL_ALPHA["stability"]
    drift = st.get("drift")
    assert isinstance(drift, dict), "stability 缺 drift 归因字典"
    assert drift["localized_to"] == "raw_signal_edge"
    assert drift["horizon_days"] == 20
    assert drift["raw_edge_corr"] == 0.799
    assert drift["raw_edge_early"] == -0.004300
    assert drift["raw_edge_late"] == 0.008196
    assert drift["raw_edge_full"] == 0.001092
    # 三种伪影必须**都被显式排除** —— 少一个就说明归因缩水（不许静默降级）
    assert set(drift["artifacts_ruled_out"]) == {
        "universe_composition", "liquidity_lookahead_2026", "portfolio_engine"}
    # 前段为负 / 后段为正，且分段窗口数与 stability 一致（防两处各说各话）
    assert drift["raw_edge_early"] < 0 < drift["raw_edge_late"]
    assert st["early_windows"] == 8 and st["late_windows"] == 7


def _canonical_number_tokens() -> set:
    """把 CANONICAL_ALPHA（含 stability）所有数值/字符串展开成可搜索 token 集合。"""
    import re

    toks = set()

    def _add(x):
        ax = abs(x)
        toks.add(f"{ax:g}")
        toks.add(f"{ax:.2f}")
        toks.add(f"{ax:.4f}")
        toks.add(f"{ax * 100:.2f}")
        toks.add(f"{ax * 100:.4f}")

    def _walk(obj):
        if isinstance(obj, dict):
            for v in obj.values():
                _walk(v)
        elif isinstance(obj, (list, tuple)):
            for v in obj:
                _walk(v)
        elif isinstance(obj, bool):
            return
        elif isinstance(obj, (int, float)):
            _add(obj)
        elif isinstance(obj, str):
            toks.add(obj)
            toks.update(re.findall(r"\d+", obj))

    _walk(S.CANONICAL_ALPHA)
    return toks


def test_decision_card_points_have_no_hardcoded_numbers():
    """证伪点：**任一**要点里出现 CANONICAL_ALPHA 里查不到的数字 → 变红（防硬编码）。

    逐条数字（含 ``9/15`` 的 9、15，日期里的 2026/04/10/07/13，百分号换算后的
    0.3025 / 0.4218，以及归因要点里的 0.4300 / 0.8196）都必须能追溯到
    ``CANONICAL_ALPHA``（含 ``stability`` / ``stability['drift']`` 及其字符串值）。

    2026-10-09 扩面：原断言只扫「稳健性」那一条，新增「漂移归因」要点后会**漏查**，
    现改为扫**全部**要点 —— 覆盖面只增不减。
    """
    import re

    _, points = S.decision_card()
    assert any("稳健性" in p for p in points), "裁定卡缺少稳健性限定语要点"
    assert any("漂移归因" in p for p in points), "裁定卡缺少漂移归因要点"

    allowed = _canonical_number_tokens()
    for p in points:
        for tok in re.findall(r"\d+(?:\.\d+)?", p):
            assert tok in allowed, (
                f"裁定卡出现无法溯源的数字 {tok!r}（疑似硬编码）：{p}")


def test_decision_card_stability_clause_reachable():
    """AST 守卫：``decision_card()`` 的稳健性文案必须**运行时可达**，不能是死代码。

    字符串/源码级断言够不着「卡前插 early ``return``」这类回归（见文件头教训）。
    此处两项：
      1. 函数体确实引用了 ``CANONICAL_ALPHA["stability"]``（文案确有数据来源）；
      2. 顶层只存在**末尾那一个** ``Return``，且末尾 ``return`` 之前不存在任何
         ``Return`` / ``Raise`` / ``st.stop()``（提前退出会让稳健性要点永不生成）。
    """
    import ast

    tree = ast.parse(_read("analysis/significance.py"))
    fn = next((n for n in tree.body
               if isinstance(n, ast.FunctionDef) and n.name == "decision_card"), None)
    assert fn is not None, "未找到 decision_card()"

    refs_stability = any(
        isinstance(n, ast.Subscript)
        and isinstance(n.slice, ast.Constant) and n.slice.value == "stability"
        for n in ast.walk(fn)
    )
    assert refs_stability, "decision_card() 未引用 CANONICAL_ALPHA['stability'] → 文案无数据来源"

    returns = [i for i, s in enumerate(fn.body) if isinstance(s, ast.Return)]
    assert returns == [len(fn.body) - 1], (
        f"decision_card() 顶层存在提前 return（{returns}）→ 稳健性文案可能不可达")

    last_return_lineno = fn.body[-1].lineno
    for stmt in fn.body[:-1]:
        for sub in ast.walk(stmt):
            assert not (isinstance(sub, (ast.Return, ast.Raise))
                        and sub.lineno < last_return_lineno), (
                "decision_card() 在末尾 return 之前存在 Return/Raise → 文案可能不可达")
            assert not (isinstance(sub, ast.Call)
                        and isinstance(sub.func, ast.Attribute)
                        and sub.func.attr == "stop"), (
                "decision_card() 存在 st.stop() → 文案可能不可达")
