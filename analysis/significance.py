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
  | ``universe``     | 组合层改买**全市场随机股**              | 信号本身有无 **alpha** | **z=+2.48（8/8），+0.0818%/笔**；⚠️ 但**不稳健**（逐窗 9/15、留一区间跨零、去一窗即转负，见 ``stability``） |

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
    "round_trip_cost": 0.00312,     # 来回摩擦 0.312%（全额口径，含已计入 ret 的滑点）
    "cost_multiple": 3.8,           # 成本 / alpha = 3.8 倍（全额 vs 毛额口径）
    "source": "backtest/_portfolio_conclusion.md:36,80-86",
    "universe_size": ("canonical 源 4917 只 / 1251 交易日（2021-08-02~2026-09-28）；"
                      "当前库 4922 只 / 1254 交易日（2026-10-08）"),
    "top_n": 500,                   # 🔴 一阶敏感参数：此前漏记导致复现不出本表
    # ⚠️ 成本口径注（**不改** cost_multiple 数值，只标口径；UI 文案随它走）：
    # ``round_trip_cost`` 0.312% 是「**全额 vs 毛额**」口径 —— 其中 0.2pp 是滑点，
    # 而滑点**已含在** ``ret``（价差比，tools/portfolio_backtest.py:232）内；两者之差
    # （ret 与 pnl 的差 = 0.1303%/笔）里真正未扣的只剩**规费 ~0.112pp/笔**。
    # 因此拿 0.312% 去扣 alpha 是**滑点重复计**，倍数被夸大约 3 倍；按同口径
    # （只扣规费）倍数约 ~1.4。「alpha < 成本」的结论不变，只是倍数要改。
    "stability": {
        "windows": 15,                        # 15 个 63 交易日 OOS 窗口
        "window_len": 63,                     # 每个窗口 63 交易日
        "positive_windows": "9/15",           # 逐窗只有 9/15 超额为正
        "binomial_p_one_sided": 0.3036,       # Binom(15,0.5) 单侧 p
        "binomial_p_two_sided": 0.6072,       # 双侧 p → 与「无 alpha」无法区分
        "loo_z_min": -0.41,                   # 留一窗口 z 区间下沿
        "loo_z_max": 4.31,                    # 留一窗口 z 区间上沿
        "drop_window": "2026-04-10~2026-07-13",   # 只去这一窗
        "drop_window_z": -0.41,               # 去掉该窗后池化 z 转负
        "early_excess": -0.003025,            # 前 8 窗超额 −0.3025%/笔
        "late_excess": 0.004218,              # 后 7 窗超额 +0.4218%/笔
        "early_windows": 8,                   # 前段窗口数
        "late_windows": 7,                    # 后段窗口数
        "trend_corr": 0.695,                  # 逐窗超额与时间序号相关（有漂移）
        "market_corr": -0.170,                # 超额与市场代理相关（几乎无关）
        "best_split_p": 0.0399,               # 切点扫描 + 2 万次置换（已校正多重比较）
        "pooled_excess": 0.000828,            # 2026-10-09 复算全样本池化 +0.0828%
        "pooled_z": 2.49,                     # 2026-10-09 复算全样本池化 z=+2.49
        # 🔴 漂移归因（2026-10-09 实测）：漂移**不在**宇宙构造 / 流动性前视 / 组合引擎，
        # 而在**信号自身的原始前瞻收益**上 —— 纯数据层检验（绕开整个组合引擎，只算
        # 「信号股 20 日前瞻收益 − 当日全市场等权均值」）复现出同一符号序列。
        "drift": {
            "localized_to": "raw_signal_edge",   # 漂移定位在信号原始前瞻收益
            "horizon_days": 20,                  # 前瞻口径 = 20 个交易日（与 max_hold 一致）
            "raw_edge_corr": 0.799,              # 纯数据层 corr(edge, 时间)
            "raw_edge_early": -0.004300,         # 前 8 窗 −0.4300%/20 日
            "raw_edge_late": 0.008196,           # 后 7 窗 +0.8196%/20 日
            "raw_edge_full": 0.001092,           # 全样本 +0.1092%
            "engine_excess_corr": 0.695,         # 组合层 corr（对照）
            "artifacts_ruled_out": [             # 以下三种伪影解释已被实验排除
                "universe_composition",          # 固定宇宙 4922→4032 只，corr 0.692→0.671
                "liquidity_lookahead_2026",      # 门槛 2e7→0 只多进 32 只票，符号序列不变
                "portfolio_engine",              # 纯数据层复现同一符号序列
            ],
        },
        "source": ("tools/walk_forward_portfolio.py 2026-10-09："
                   "top_n=500 slots=1500 init_cash=1e9 preset=allowup "
                   "score=composite random_mode=universe，15 个 63 日 OOS 窗口"),
    },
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
        f" → 极薄且时变不稳，覆盖不住成本，不具备实盘条件。"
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
    stab = a["stability"]
    points.append(
        f"⚠️ 稳健性：逐窗（{stab['windows']} 个 {stab['window_len']} 日 OOS）"
        f"仅 {stab['positive_windows']} 为正（p={stab['binomial_p_one_sided']:.2f}）；"
        f"留一窗口后 z ∈ [{stab['loo_z_min']:+.2f}, {stab['loo_z_max']:+.2f}]，"
        f"去掉 {stab['drop_window']} 一窗即转负；"
        f"前 {stab['early_windows']} 窗 {stab['early_excess'] * 100:+.4f}% / "
        f"后 {stab['late_windows']} 窗 {stab['late_excess'] * 100:+.4f}%，"
        f"呈与市场涨跌无关的时变漂移（与市场代理相关 {stab['market_corr']:+.2f}）。"
        f"→ 不应把全样本 z 读作「稳定的选股 alpha」。"
    )
    # ⚠️ 归因要点：数字全部取自 ``stab['drift']``（与稳健性要点同源，无硬编码）。
    # 缺 ``drift`` 时整条**不加**（降级），而不是拼出半句空话。
    drift = stab.get("drift")
    if drift:
        points.append(
            f"⚠️ 漂移归因：该漂移已排除宇宙构造 / 流动性前视 / 组合引擎三种伪影，"
            f"定位在**信号自身的原始前瞻收益**上 —— 绕开整个组合引擎，只算"
            f"「信号股 {drift['horizon_days']} 日前瞻收益 − 当日全市场等权均值」，"
            f"即复现出同一符号序列（corr={drift['raw_edge_corr']:+.3f}；"
            f"前 {stab['early_windows']} 窗 {drift['raw_edge_early'] * 100:+.4f}% / "
            f"后 {stab['late_windows']} 窗 {drift['raw_edge_late'] * 100:+.4f}%）。"
            f"机制未明 → 更像结构性/数据层面的变化，而不是可交易的稳定 alpha，"
            f"故应压低信心，而非寻找择时开关。"
        )
    return verdict, points


def decision_banner() -> str:
    """固定的对照结论行，供各工具在打印 z 之后附上。

    由 ``decision_card()`` 的 verdict 派生（UI 与 CLI 同源），再补出处。
    """
    verdict, _ = decision_card()
    return f"{verdict}口径表见 analysis/significance.py；来源：{CANONICAL_ALPHA['source']}"
