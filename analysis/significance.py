# -*- coding: utf-8 -*-
"""
置换检验「口径」的唯一事实来源 —— 让 z 再也不可能被裸引。

背景（2026-10-07「口径加固」）
============================
本仓对**同一个策略**跑过三套**完全不同**的随机对照，测的是**三件不同的事**，
但过去被混为一谈，直接导致过一处错误结论（「选股 alpha = 0，z=+0.55」）。

权威出处：``backtest/_portfolio_conclusion.md``

  | 对照          | 构造                                     | 测什么              | 结果（权威）                |
  |---------------|------------------------------------------|---------------------|-----------------------------|
  | ``stock_timing`` | 打乱**该股自己的**信号日期              | 个股**择时**        | z=+19.68，+0.79%/笔         |
  | ``score_rank``   | 组合层打乱**信号股排序**（仍买信号股）  | 打分排序有无**增量**| z=+0.55 → **无**            |
  | ``universe``     | 组合层改买**全市场随机股**              | 信号本身有无 **alpha** | **z=+2.48（8/8），+0.0818%/笔** |

🔴 关键教训（`_portfolio_conclusion.md:19-20`）：
``score_rank`` 对照组买的**仍然是信号股**，只把打分排序打乱 —— 它只能测
「打分排序」是否有增量，**测不到**「选一只信号股 vs 买一只随机股」是否有 alpha。
把它读成「选股无 alpha」是**口径误读**。

🔴 唯一决策口径 = ``universe``（见 ``DECISION_MODE``）。

本模块**只有纯常量与纯函数，无任何 DB / 网络依赖**，可被任意工具安全 import。
"""
from __future__ import annotations

import math

__all__ = [
    "CONTROL_MODES",
    "DECISION_MODE",
    "CANONICAL_ALPHA",
    "UnknownControlMode",
    "control_label",
    "format_z_line",
    "decision_card",
    "decision_banner",
]


# ── 三种随机对照：key → 一句话定义 ─────────────────────────────────
CONTROL_MODES: dict[str, str] = {
    "stock_timing": "逐股层：打乱该股自己的信号日期（该股回踩日买 vs 该股随机日买），测个股择时",
    "score_rank": "组合层 shuffle：打乱信号股的排序（仍买信号股），测打分排序有无增量",
    "universe": "组合层 universe：改买全市场随机股，测信号本身有无 alpha（唯一决策口径）",
}

# ── 唯一可用于「选股 alpha」决策的口径 ─────────────────────────────
# 只有 universe 换了**股票池**（信号股 → 全市场随机股），因此只有它能回答
# 「选这只股」相对「随便买一只」到底有没有超额。score_rank 仍买信号股，
# 只能测打分排序；stock_timing 只测个股择时。
DECISION_MODE: str = "universe"

# ── 权威数字（集中一处，防止被悄悄改；请勿在别处硬编码） ───────────
CANONICAL_ALPHA: dict = {
    "per_trade": 0.000818,          # +0.0818%/笔
    "z": 2.48,                      # universe 对照 z（8/8 方向稳定）
    "better": "8/8",                # 8 次置换全部比真实策略更差
    "round_trip_cost": 0.00312,     # 来回摩擦 0.312%
    "cost_multiple": 3.8,           # 成本 / alpha = 3.8 倍
    "source": "backtest/_portfolio_conclusion.md:36,80-86",
    "universe_size": "4917 只 / 1251 交易日",
}


class UnknownControlMode(ValueError):
    """未知的对照口径 —— 绝不静默降级为默认值或空串。"""


_LABELS: dict[str, str] = {
    "stock_timing": "个股择时 | stock_timing",
    "score_rank": "打分排序增量 | score_rank",
    "universe": "选股 alpha | universe",
}


def control_label(mode: str) -> str:
    """返回人读口径标签；未知 ``mode`` 抛 ``UnknownControlMode``（不猜、不返回空串）。"""
    try:
        return _LABELS[mode]
    except KeyError:
        raise UnknownControlMode(
            f"未知的置换对照口径 {mode!r}；合法取值：{sorted(CONTROL_MODES)}"
        ) from None


def format_z_line(mode: str, z, better=None, n=None) -> str:
    """产出一行**带口径标签**的 z。

    例：``format_z_line("universe", 2.48, "8/8")`` →
    ``'z=+2.48  [选股 alpha | universe] （8/8）'``。

    - ``better`` 为 None → 省略百分位（降级）。
    - ``n`` 为 None 且 ``better`` 非 None → 只显示 ``better``。
    - ``z`` 为 None / NaN → 显示 ``z=n/a``。
    """
    label = control_label(mode)          # 未知 mode 在此抛异常
    if z is None or (isinstance(z, float) and math.isnan(z)):
        line = "z=n/a"
    else:
        line = f"z={float(z):+.2f}"
    line += f"  [{label}]"
    if better is not None:
        line += f" （{better}/{n}）" if n is not None else f" （{better}）"
    return line


def decision_card() -> tuple[str, list[str]]:
    """裁定卡的文案：``(verdict, points)``，供 UI 组件直接渲染。

    与 ``decision_banner()`` 同源（后者由本函数的 verdict 派生），因此
    **UI 与 CLI 的措辞、数字永远一致**，不会各说各话。
    数字全部由 ``CANONICAL_ALPHA`` / ``CONTROL_MODES`` 拼出，无字面量。
    """
    a = CANONICAL_ALPHA
    verdict = (
        f"决策口径（唯一）= {DECISION_MODE}：选股 alpha "
        f"{a['per_trade'] * 100:+.4f}%/笔，z={a['z']:+.2f}（{a['better']}）；"
        f"来回成本 {a['round_trip_cost'] * 100:.3f}% = alpha 的 {a['cost_multiple']} 倍"
        f" → 极薄，覆盖不住成本，不具备实盘条件。"
    )
    # ⚠️ 此处刻意**不**直接搬 CONTROL_MODES 的原值：那三句是为「枚举定义」写的，
    # 嵌进卡片会与 DECISION_MODE / 标签名重复（曾出现「唯一决策口径 = universe：
    # 组合层 universe：…（唯一决策口径）」这种同句三遍 universe 的啰嗦句）。
    # 卡片只讲**差别**——是否换了股票池，那才是三个口径唯一的功能性分野。
    others = "、".join(
        control_label(k) for k in CONTROL_MODES if k != DECISION_MODE
    )
    points = [
        f"唯一决策口径 = {DECISION_MODE}：只有它换了股票池（信号股 → 全市场随机股），"
        f"也只有它能回答「选股有没有 alpha」。",
        f"⚠️ 另两条口径（{others}）测的是别的事，不得当作选股结论 —— "
        f"它们都没换股票池，回答不了「选一只信号股 vs 随便买一只」；"
        f"其中打分排序那条最易被误读成「选股无 alpha」（它仍买信号股，只测排序增量）。",
        f"宇宙 {a['universe_size']}；出处 {a['source']}。",
    ]
    return verdict, points


def decision_banner() -> str:
    """固定的对照结论行，供各工具在打印 z 之后附上。

    由 ``decision_card()`` 的 verdict 派生（UI 与 CLI 同源），再补出处。
    """
    verdict, _ = decision_card()
    return f"{verdict}口径表见 analysis/significance.py；来源：{CANONICAL_ALPHA['source']}"
