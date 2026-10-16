# -*- coding: utf-8 -*-
"""守卫：策略注册表（``strategies/registry.py``）是「新增一个策略只需改 1 处」的
唯一权威来源，且全部消费点（app / sidebar / tab2 / tab3 / tab16 / main）派生自它。

🔴 证伪力映射（改坏了哪个会红）
------------------------------------------------
| 变异 | 结果 |
|---|---|
| 注册表条目数 ≠ 8 / id 或 label 重复 | ``test_registry_shape_and_uniqueness`` 红 |
| 调换注册表顺序（侧边栏下拉框顺序改变） | ``test_registry_order_matches_legacy`` 红 |
| 某消费点重新写回「显示名 → 策略类」硬编码字典 | ``test_no_hardcoded_label_to_class_maps`` 红 |
| 某消费点重新写回 ``if name == "显示名"`` 链 | ``test_no_label_if_chains`` 红 |
| 某消费点丢掉注册表引用 | ``test_consumers_reference_registry`` 红 |
| ``params_schema`` 出现 ``cls.params`` 不认识的键 | ``test_schema_keys_subset_of_cls_params`` 红 |
| schema 的 ``default`` 类型与 ``step`` 不匹配 | ``test_widget_type_contract`` 红 |
| 某策略参数键集合发生漂移（行为变更） | ``test_param_keys_match_baseline`` 红 |
| CLI（main.py）子集被改成全量 | ``test_cli_subset_preserved`` 红 |
| tab16 批量回测子集被改成全量 | ``test_batch_subset_preserved`` 红 |

口径说明（``params_schema`` vs ``cls.params``）
------------------------------------------------
``cls.params``（backtrader 合并基类后）含风控/元信息等全部参数；``params_schema``
只暴露「侧边栏策略参数区」需要调节的那部分，是 ``cls.params`` 的**子集**。
断言口径：schema 的每个 ``key`` 都必须 ∈ ``cls.params`` 的参数键集合
（不允许出现策略根本不认识的、sidebar 也不会传的键）；反向允许 schema 不含
``cls.params`` 的某些键（如 KDJ 的 ``period_dslow``，历史侧边栏从未暴露）。

``test_param_keys_match_baseline`` 的期望值是重构前用探针实测的**基线**：调用
``render_backtest_params`` 后 ``st.session_state["params"]`` 的键集合，即
「侧边栏参数键 = schema 键 ∪ {stop_loss, take_profit, position_pct}」。硬编码在
测试里，故与实现无关，能真正锁住行为。

AST 而非子串断言的原因：``tabs/tab16_advanced.py`` 正文里 ``"MACD"`` / ``RSI``
是技术指标文本（图表名、指标名），做朴素子串断言会误报；因此本测试只匹配
「``{显示名: XxxStrategy}`` 字典值」与「``== "显示名"`` 比较」两种结构。
"""
from __future__ import annotations

import ast
import pathlib

from strategies.registry import STRATEGIES

_REPO = pathlib.Path(__file__).resolve().parent.parent

# 重构前 app.py ``STRATEGY_MAP`` 的键顺序（必须逐字保持，否则下拉框顺序变化）
LEGACY_LABELS = [
    "双均线 (MA Cross)",
    "MACD",
    "RSI 超买超卖",
    "布林带 (Bollinger)",
    "三均线 (Triple MA)",
    "KDJ",
    "唐奇安通道 (Donchian)",
    "ATR动态跟踪",
]

# 需从注册表派生策略清单的消费点
CONSUMER_FILES = [
    "app.py",
    "main.py",
    "tabs/tab2_compare.py",
    "tabs/tab16_advanced.py",
]

# 额外不得再出现「显示名」分支链的文件（sidebar 的参数表单已数据驱动化）
NO_LABEL_BRANCH_FILES = CONSUMER_FILES + ["ui/sidebar.py"]

# 侧边栏统一风控参数（非策略参数，注册表不负责）
RISK_KEYS = {"stop_loss", "take_profit", "position_pct"}

# 重构前实测基线：render_backtest_params 对每个策略写入 session_state["params"] 的键集合
BASELINE_PARAM_KEYS = {
    "双均线 (MA Cross)": {"fast_period", "slow_period",
                          "stop_loss", "take_profit", "position_pct"},
    "MACD": {"fast_period", "slow_period", "signal_period",
             "stop_loss", "take_profit", "position_pct"},
    "RSI 超买超卖": {"rsi_period", "oversold", "overbought",
                     "stop_loss", "take_profit", "position_pct"},
    "布林带 (Bollinger)": {"period", "devfactor",
                           "stop_loss", "take_profit", "position_pct"},
    "三均线 (Triple MA)": {"fast_period", "mid_period", "slow_period",
                           "stop_loss", "take_profit", "position_pct"},
    "KDJ": {"period", "period_dfast", "upper", "lower",
            "stop_loss", "take_profit", "position_pct"},
    "唐奇安通道 (Donchian)": {"period", "stop_loss", "take_profit", "position_pct"},
    "ATR动态跟踪": {"fast_period", "slow_period", "atr_period", "atr_mult",
                    "stop_loss", "take_profit", "position_pct"},
}


def _source(rel: str) -> str:
    return (_REPO / rel).read_text(encoding="utf-8")


def _tree(rel: str) -> ast.Module:
    return ast.parse(_source(rel))


def _assigned_tuple(rel: str, var_name: str):
    """返回 ``var_name = ("a", "b", ...)`` 里的字符串元组（找不到返回 None）。"""
    for node in ast.walk(_tree(rel)):
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == var_name \
                        and isinstance(node.value, ast.Tuple):
                    return tuple(e.value for e in node.value.elts
                                 if isinstance(e, ast.Constant))
    return None


def test_registry_shape_and_uniqueness():
    assert len(STRATEGIES) == 8, [s["id"] for s in STRATEGIES]
    ids = [s["id"] for s in STRATEGIES]
    labels = [s["label"] for s in STRATEGIES]
    assert len(set(ids)) == 8, ids
    assert len(set(labels)) == 8, labels
    for s in STRATEGIES:
        assert isinstance(s["cls"], type), s["id"]
        assert s["params_schema"], s["id"]


def test_registry_order_matches_legacy():
    assert [s["label"] for s in STRATEGIES] == LEGACY_LABELS


def test_consumers_reference_registry():
    for rel in CONSUMER_FILES:
        src = _source(rel)
        assert "strategies.registry" in src and "STRATEGIES" in src, (
            f"{rel} 未从注册表派生策略清单")


def test_no_hardcoded_label_to_class_maps():
    """任何文件都不得再出现 ``{显示名: XxxStrategy}`` 的硬编码字典。"""
    offenders = []
    for rel in NO_LABEL_BRANCH_FILES:
        for node in ast.walk(_tree(rel)):
            if isinstance(node, ast.Dict):
                for k, v in zip(node.keys, node.values):
                    if (isinstance(k, ast.Constant) and k.value in LEGACY_LABELS
                            and isinstance(v, ast.Name) and v.id.endswith("Strategy")):
                        offenders.append((rel, k.value, node.lineno))
    assert not offenders, f"发现硬编码「显示名 → 策略类」映射: {offenders}"


def test_no_label_if_chains():
    """任何文件都不得再用 ``== "显示名"`` 链区分策略。"""
    offenders = []
    for rel in NO_LABEL_BRANCH_FILES:
        for node in ast.walk(_tree(rel)):
            if isinstance(node, ast.Compare):
                for c in node.comparators:
                    if isinstance(c, ast.Constant) and c.value in LEGACY_LABELS:
                        offenders.append((rel, c.value, node.lineno))
    assert not offenders, f"发现硬编码「显示名」分支: {offenders}"


def test_schema_keys_subset_of_cls_params():
    for s in STRATEGIES:
        declared = set(s["cls"].params._getkeys())
        schema_keys = {p["key"] for p in s["params_schema"]}
        assert schema_keys, f"{s['id']} 的 params_schema 为空"
        assert schema_keys <= declared, (
            f"{s['id']} schema 出现 cls.params 不认识的键: {schema_keys - declared}")


def test_widget_type_contract():
    """default 的 Python 类型决定控件类型；step 必须与该类型相符。"""
    for s in STRATEGIES:
        for p in s["params_schema"]:
            d = p["default"]
            assert isinstance(d, (int, float)) and not isinstance(d, bool), (s["id"], p)
            assert p["min"] <= d <= p["max"], (s["id"], p)
            if isinstance(d, float):
                assert isinstance(p["step"], float), (s["id"], p)
            else:
                assert isinstance(p["step"], int), (s["id"], p)


def test_opt_params_contract():
    for s in STRATEGIES:
        assert s["opt_params"], s["id"]
        for o in s["opt_params"]:
            assert o["type"] in ("int", "float"), (s["id"], o)
            assert o["min"] <= o["default"] <= o["max"], (s["id"], o)


def test_param_keys_match_baseline():
    """侧边栏参数键 = schema 键 ∪ 风控键，且与重构前实测基线完全一致。"""
    assert {s["label"] for s in STRATEGIES} == set(BASELINE_PARAM_KEYS)
    for s in STRATEGIES:
        keys = {p["key"] for p in s["params_schema"]} | RISK_KEYS
        assert keys == BASELINE_PARAM_KEYS[s["label"]], (
            s["label"], keys ^ BASELINE_PARAM_KEYS[s["label"]])


def test_cli_subset_preserved():
    """main.py CLI 刻意只保留 ma_cross/macd/rsi 三个既有子集（行为不变）。"""
    assert _assigned_tuple("main.py", "_CLI_STRATEGY_IDS") == ("ma_cross", "macd", "rsi")


def test_batch_subset_preserved():
    """tab16 批量回测刻意只保留 4 个既有子集（勿改为全量 8 条）。"""
    assert _assigned_tuple("tabs/tab16_advanced.py", "_BATCH_IDS") == (
        "ma_cross", "macd", "rsi", "bollinger")
