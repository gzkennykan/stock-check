"""M1 回归护栏 —— 「全 17 处硬编码 252」的防回退守卫 + 绩效页信息比率接通。

三块职责
--------
1. **反硬编码 252（AST 口径）**：10 个生产模块内不得再出现数值型 ``ast.Constant``
   其 value == 252（字符串 / 注释不计；``config.py`` 为唯一定义处，排除）。
2. **正向断言**：曾用 252 做年化的模块必须继续引用 ``config`` 常量
   ``TRADING_DAYS_PER_YEAR``（防止「删掉 252 顺手把年化也删了」）。
3. **信息比率接通**：``tabs.tab_performance._resolve_benchmark_returns`` 的四分支
   + ``data.performance.compute_metrics`` 在传入 ``benchmark_returns`` 后确实出数。

⚠️ 证伪力：本文件自带 ``test_guard_has_falsification_power``（人为造 252 必须被检出）；
   另有 Lead 实测的「改回字面量 → 变红 → 还原」流程，见 M1 交付报告。
"""
import ast
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from data.performance import compute_metrics                      # noqa: E402
from tabs.tab_performance import _resolve_benchmark_returns       # noqa: E402

_MAGIC = 252                       # 修复前被硬编码的年化周期数
_CONST_NAME = "TRADING_DAYS_PER_YEAR"

# ① AST 扫描范围：生产代码里曾出现 252 的 10 个模块（config.py 是唯一定义处，排除）
_TARGET_MODULES = (
    "data/performance.py",
    "analysis/metrics.py",
    "backtest/portfolio.py",
    "data/market_regime.py",
    "data/technicals.py",
    "data/factors.py",
    "data/ml_factors.py",
    "backtest_utils.py",
    "tabs/tab1_backtest.py",
    "tabs/tab_performance.py",
)

# ② 正向断言范围：曾以 252 做「年化周期数 / SQL 年化」的模块（必须继续引用常量）。
#    backtest_utils / tab1_backtest / tab_performance 从未含 252，不强制引用。
_MODULES_REQUIRING_CONST = (
    "data/performance.py",
    "analysis/metrics.py",
    "backtest/portfolio.py",
    "data/market_regime.py",
    "data/technicals.py",
    "data/factors.py",
    "data/ml_factors.py",
)


# ══════════════════════ 工具 ══════════════════════

def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _numeric_252_lines(path: Path) -> list[int]:
    """返回文件中**数值型** 252 常量所在行号（bool 不计；字符串/注释天然不计）。"""
    hits: list[int] = []
    for node in ast.walk(_parse(path)):
        if (isinstance(node, ast.Constant)
                and isinstance(node.value, int)
                and not isinstance(node.value, bool)
                and node.value == _MAGIC):
            hits.append(node.lineno)
    return hits


def _references_const(path: Path) -> bool:
    """模块是否引用（import 或 Name 使用）``TRADING_DAYS_PER_YEAR``。"""
    for node in ast.walk(_parse(path)):
        if isinstance(node, ast.Name) and node.id == _CONST_NAME:
            return True
        if isinstance(node, ast.ImportFrom):
            if any((a.asname or a.name) == _CONST_NAME for a in node.names):
                return True
        if isinstance(node, ast.Import):
            if any(a.asname == _CONST_NAME for a in node.names):
                return True
    return False


# ══════════════════════ 1. 反硬编码 252（AST） ══════════════════════

@pytest.mark.parametrize("rel", _TARGET_MODULES)
def test_no_numeric_252_in_module(rel):
    """每个目标模块都不得再含数值型 252 常量。"""
    p = _ROOT / rel
    assert p.exists(), f"目标模块不存在：{rel}"
    hits = _numeric_252_lines(p)
    assert hits == [], (
        f"{rel} 仍含硬编码 252（行 {hits}）；"
        f"应改用 config.{_CONST_NAME}（年化）或 config.MIN_YEARS_FLOOR（下限守卫）。"
    )


def test_scan_covers_all_target_modules():
    """护栏范围不得静默为空：10 个模块必须全部实际扫到。"""
    scanned = [rel for rel in _TARGET_MODULES if (_ROOT / rel).exists()]
    assert len(scanned) == len(_TARGET_MODULES) == 10


def test_config_is_sole_definition_of_magic():
    """config.py 是 252 的唯一定义处（唯一豁免），且值仍为 252。"""
    from config import TRADING_DAYS_PER_YEAR
    assert TRADING_DAYS_PER_YEAR == _MAGIC
    cfg_hits = _numeric_252_lines(_ROOT / "config.py")
    assert cfg_hits, "config.py 未出现 252：年化常量定义疑似被改动"
    # config.py 的 252 只应出现在 TRADING_DAYS_PER_YEAR 的定义行
    src = (_ROOT / "config.py").read_text(encoding="utf-8").splitlines()
    assert any("TRADING_DAYS_PER_YEAR" in src[ln - 1] for ln in cfg_hits), (
        "config.py 的 252 不再位于 TRADING_DAYS_PER_YEAR 定义行"
    )


def test_min_years_floor_derived_from_const():
    """下限守卫常量 = 1 / TRADING_DAYS_PER_YEAR（语义独立、由年化常量派生）。"""
    from config import MIN_YEARS_FLOOR, TRADING_DAYS_PER_YEAR
    assert MIN_YEARS_FLOOR == 1 / TRADING_DAYS_PER_YEAR


# ══════════════════════ 2. 正向断言（年化未丢） ══════════════════════

@pytest.mark.parametrize("rel", _MODULES_REQUIRING_CONST)
def test_module_still_references_const(rel):
    """曾用 252 做年化的模块必须继续引用 config 常量（否则年化被误删）。"""
    p = _ROOT / rel
    assert p.exists(), f"目标模块不存在：{rel}"
    assert _references_const(p), (
        f"{rel} 不再引用 {_CONST_NAME}："
        "疑似「删 252 时把年化逻辑一并删掉」，请复核。"
    )


# ══════════════════════ 3. 证伪力（自带） ══════════════════════

def test_guard_has_falsification_power(tmp_path):
    """人为造出硬编码 252 → 检测器必须变红（否则护栏是空操作）。"""
    bad = tmp_path / "bad_annualize.py"
    bad.write_text("vol = rets.std() * (252 ** 0.5)\nyears = max(days / 365.0, 1 / 252)\n",
                   encoding="utf-8")
    hits = _numeric_252_lines(bad)
    assert sorted(hits) == [1, 2], f"检测器漏检硬编码 252：{hits}"


def test_guard_ignores_string_and_comment(tmp_path):
    """字符串 / 注释里的 '252' 不算硬编码（避免误报，also 证明按 AST 而非正则）。"""
    ok = tmp_path / "ok_strings.py"
    ok.write_text(
        'DOC = "SQRT(252) 只是历史注释"\n'
        "# 这里写 252 也不该命中（注释）\n"
        "X = 25 + 2\n",
        encoding="utf-8",
    )
    assert _numeric_252_lines(ok) == []


def test_const_reference_detector(tmp_path):
    """正向检测器自身可证伪：无引用 → False，有引用 → True。"""
    no_ref = tmp_path / "no_ref.py"
    no_ref.write_text("x = 252\n", encoding="utf-8")
    assert _references_const(no_ref) is False

    ref = tmp_path / "ref.py"
    ref.write_text("from config import TRADING_DAYS_PER_YEAR\nvol = r * TRADING_DAYS_PER_YEAR\n",
                   encoding="utf-8")
    assert _references_const(ref) is True


# ══════════════════════ 4. _resolve_benchmark_returns 四分支 ══════════════════════

def _bm_equity(n: int = 40, seed: int = 1, start: str = "2022-01-03") -> pd.Series:
    rng = np.random.default_rng(seed)
    rets = rng.normal(0.0004, 0.011, n)
    idx = pd.bdate_range(start, periods=n)
    return pd.Series(1.0e6 * np.cumprod(1.0 + rets), index=idx, dtype=float)


def test_resolve_branch_csv():
    """分支 1：CSV 来源 → 无基准 + 明确原因。"""
    bm, reason = _resolve_benchmark_returns(
        {"bm_equity": _bm_equity()}, source_is_csv=True)
    assert bm is None
    assert reason == "本地上传的 CSV 不含基准序列"


def test_resolve_branch_empty_result():
    """分支 2：无回测结果（None / 空 dict）→ 尚未运行回测。"""
    for empty in (None, {}):
        bm, reason = _resolve_benchmark_returns(empty, source_is_csv=False)
        assert bm is None
        assert reason == "尚未运行回测"


def test_resolve_branch_legacy_format_missing_key():
    """分支 3：旧格式（无 bm_equity 键）→ 提示重跑；reason 非空。"""
    legacy = {"equity_curve": _bm_equity(), "trades": [], "symbol": "600000"}
    bm, reason = _resolve_benchmark_returns(legacy, source_is_csv=False)
    assert bm is None
    assert reason and "旧版回测结果不含基准序列" in reason


def test_resolve_branch_bad_bm_equity_uses_benchmark_error():
    """分支 4a：bm_equity 非法（None / 过短 / index 非唯一）→ 用 benchmark_error 说明。"""
    # None
    bm, reason = _resolve_benchmark_returns(
        {"bm_equity": None, "benchmark_error": "指数取数超时"}, source_is_csv=False)
    assert bm is None and reason == "指数取数超时"
    # 长度 < 2
    bm, reason = _resolve_benchmark_returns(
        {"bm_equity": pd.Series([1.0], index=pd.to_datetime(["2022-01-03"]))},
        source_is_csv=False)
    assert bm is None and reason              # 回落到通用文案（非空）
    # index 非唯一
    idx = pd.to_datetime(["2022-01-03", "2022-01-03", "2022-01-04"])
    dup = pd.Series([1.0, 1.1, 1.2], index=idx, dtype=float)
    bm, reason = _resolve_benchmark_returns({"bm_equity": dup}, source_is_csv=False)
    assert bm is None and reason


def test_resolve_branch_normal():
    """分支 5：正常 bm_equity → 返回日收益 Series，reason 为 None。"""
    src = _bm_equity(n=30, seed=7)
    bm, reason = _resolve_benchmark_returns({"bm_equity": src}, source_is_csv=False)
    assert reason is None
    assert isinstance(bm, pd.Series)
    pd.testing.assert_series_equal(bm, src.pct_change().dropna())


# ══════════════════════ 5. 信息比率接通（IR 真的出数） ══════════════════════

def _equity(n: int = 60, seed: int = 3, start: str = "2022-01-03") -> pd.Series:
    rng = np.random.default_rng(seed)
    rets = rng.normal(0.0006, 0.012, n)
    idx = pd.bdate_range(start, periods=n)
    return pd.Series(1.0e6 * np.cumprod(1.0 + rets), index=idx, dtype=float)


def test_ir_non_none_when_benchmark_overlaps():
    """有重叠日期的 bm_equity → compute_metrics 的 information_ratio 非 None。"""
    equity = _equity(seed=3)
    bm_equity = _bm_equity(n=60, seed=4, start="2022-01-03")
    dr = equity.pct_change().dropna()
    bm_ret = bm_equity.pct_change().dropna()

    metrics = compute_metrics(equity, dr, [], benchmark_returns=bm_ret)
    assert metrics["information_ratio"] is not None          # 修复前恒 None


def test_ir_none_when_benchmark_disjoint():
    """bm_equity 与 equity 日期完全不相交 → IR None，且解析函数不抛异常。"""
    equity = _equity(n=30, seed=5, start="2022-01-03")
    bm_equity = _bm_equity(n=30, seed=6, start="2023-01-03")   # 挪一年 → 不相交
    dr = equity.pct_change().dropna()

    bm_ret, reason = _resolve_benchmark_returns(
        {"bm_equity": bm_equity}, source_is_csv=False)          # 不得抛异常
    assert bm_ret is not None and reason is None

    metrics = compute_metrics(equity, dr, [], benchmark_returns=bm_ret)
    assert metrics["information_ratio"] is None


def test_none_benchmark_matches_default_and_only_ir_differs():
    """benchmark_returns=None 时输出与不传逐键一致；传入后**仅** IR 键变化。"""
    equity = _equity(seed=9)
    dr = equity.pct_change().dropna()

    m_default = compute_metrics(equity, dr, [])
    m_none = compute_metrics(equity, dr, [], benchmark_returns=None)
    assert m_default == m_none                                # 逐键一致
    assert m_default["information_ratio"] is None

    bm_ret = _bm_equity(n=60, seed=10, start="2022-01-03").pct_change().dropna()
    m_with = compute_metrics(equity, dr, [], benchmark_returns=bm_ret)
    assert m_with["information_ratio"] is not None
    for k, v in m_none.items():                               # 其余键一律不变
        if k == "information_ratio":
            continue
        assert m_with[k] == v, f"接通基准后非 IR 键 {k} 被意外改动"
