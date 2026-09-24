"""信息比率（IR）口径统一回归测试 —— GIPS 现行标准的「金标准」哨兵。

唯一口径（全库）::

    active = r_p − r_b                        （按 index 对齐后）
    TE     = std(active, ddof=1) × sqrt(252)
    IR     = mean(active) × 252 / TE
           = mean(active) / std(active, ddof=1) × sqrt(252)

分子是**算术**年化超额（GIPS 现行标准已用算术均值差取代旧的几何均值差，见
NBIM《GIPS 合规手册》Information Ratio 脚注 1；分母为样本标准差 n−1）。

固定序列的 oracle（Lead 独立复算，见下注释）：:

    RP = [ 0.01, -0.02,  0.03,  0.00,  0.01,  0.02]
    RB = [ 0.00, -0.01,  0.02,  0.01,  0.00,  0.00]
    active = RP − RB = [ 0.01, -0.01,  0.01, -0.01,  0.01,  0.02]
    mean(active)      = 0.005
    std(active,ddof=1) = 0.012247448713915891
    TE = 0.012247448713915891 × sqrt(252) = 0.19442222095223582
    IR = 0.005 × 252 / 0.19442222095223582 = 6.4807406984078595   ← 默认口径

本测试对三种最易犯的错法具备证伪力：
    * ddof 写成 0     → IR 落到 7.099295739719539（应 6.4807406984078595）
    * 分子用几何均值差 → IR 落到 6.37823549626799（应 6.4807406984078595）
    * 仅比 len()、按位置相减而不核对日期 → 见不相交 index 护栏
"""
import io
import os
import re
import sys
import tokenize
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from analysis.metrics import (
    compute_benchmark_metrics,
    compute_information_ratio,
)
from data.performance import compute_metrics

# ── 固定序列与 oracle（勿改）──────────────────────────────────────────────
RP = [0.01, -0.02, 0.03, 0.00, 0.01, 0.02]
RB = [0.00, -0.01, 0.02, 0.01, 0.00, 0.00]
_IR_DEFAULT = 6.4807406984078595      # ddof=1，算术分子，periods=252
_TE_DEFAULT = 0.19442222095223582
_IR_DDOF0 = 7.099295739719539         # ddof=0（错法）
_IR_GEOMETRIC = 6.37823549626799      # 几何均值差分子（旧写法）


# ══════════════════════ 1. oracle 值（逐位相等） ══════════════════════

def test_oracle_ir_and_te_bit_exact():
    """默认口径（ddof=1、periods=252、算术分子）逐位等于手算 oracle。"""
    ir, te = compute_information_ratio(RP, RB)
    assert ir == _IR_DEFAULT          # 逐位相等（非 approx）
    assert te == _TE_DEFAULT


def test_oracle_with_pandas_series_same_index():
    """同一序列以 Series（同 index）传入，结果与 list 路径逐位一致。"""
    idx = pd.bdate_range("2022-01-03", periods=len(RP))
    sr = pd.Series(RP, index=idx, dtype=float)
    br = pd.Series(RB, index=idx, dtype=float)
    ir, te = compute_information_ratio(sr, br)
    assert ir == _IR_DEFAULT
    assert te == _TE_DEFAULT


# ══════════════════════ 2. 契约（公式等价） ══════════════════════

def test_contract_formula():
    """契约：IR == mean(active)/std(active,ddof=1)*sqrt(252)，TE == std*sqrt(252)。"""
    active = np.asarray(RP, dtype=float) - np.asarray(RB, dtype=float)
    ir, te = compute_information_ratio(RP, RB)
    assert te == pytest.approx(float(active.std(ddof=1) * np.sqrt(252)), rel=1e-12)
    assert ir == pytest.approx(
        float(active.mean() / active.std(ddof=1) * np.sqrt(252)), rel=1e-12)


def test_periods_parameter_scales_sqrt():
    """periods 参数生效：TE 与 IR 均按 sqrt(periods) 缩放。"""
    ir252, te252 = compute_information_ratio(RP, RB, periods=252)
    ir52, te52 = compute_information_ratio(RP, RB, periods=52)
    factor = float(np.sqrt(52 / 252))
    assert te52 == pytest.approx(te252 * factor, rel=1e-12)
    assert ir52 == pytest.approx(ir252 * factor, rel=1e-12)


# ══════════════════════ 3. 证伪力（ddof / 几何分子） ══════════════════════

def test_ddof0_differs_from_ddof1():
    """证伪：若 ddof 被写成 0，IR 会落到 7.099295...，与默认口径不同。"""
    ir0, _ = compute_information_ratio(RP, RB, ddof=0)
    ir1, _ = compute_information_ratio(RP, RB, ddof=1)
    assert ir0 == pytest.approx(_IR_DDOF0, rel=1e-12)
    assert ir0 != ir1                                  # 断言非恒真
    assert ir1 != pytest.approx(ir0, abs=1e-6)


def _geometric_numerator_ir(rp, rb, periods: int = 252, ddof: int = 1):
    """旧 GIPS 写法：分子 = (几何均值_p − 几何均值_b) × periods（已被算术差取代）。"""
    rpa = np.asarray(rp, dtype=float)
    rba = np.asarray(rb, dtype=float)
    gm_p = float(np.exp(np.mean(np.log1p(rpa))))
    gm_b = float(np.exp(np.mean(np.log1p(rba))))
    active = rpa - rba
    te = float(active.std(ddof=ddof) * np.sqrt(periods))
    return (gm_p - gm_b) * periods / te, te


def test_geometric_numerator_is_caught():
    """证伪：几何分子版本与现行（算术）实现不相等 → 旧写法必被本测试抓到。"""
    ir_geo, _ = _geometric_numerator_ir(RP, RB)
    ir_now, _ = compute_information_ratio(RP, RB)
    assert ir_geo == pytest.approx(_IR_GEOMETRIC, rel=1e-12)
    assert ir_now == _IR_DEFAULT
    assert ir_geo != pytest.approx(ir_now, abs=1e-6)


# ══════════════════════ 4. 日期对齐护栏 ══════════════════════

def test_disjoint_index_returns_none_pair():
    """两个长度相等但 index 完全不相交的 Series → (None, None)。"""
    n = 20
    vals = np.linspace(0.001, 0.02, n)
    idx_a = pd.bdate_range("2022-01-03", periods=n)
    idx_b = pd.bdate_range("2023-01-03", periods=n)      # 整体挪一年
    sr = pd.Series(vals, index=idx_a, dtype=float)
    br = pd.Series(vals, index=idx_b, dtype=float)

    assert len(sr) == len(br)                            # 长度相等（旧守卫会放行）
    assert len(sr.index.intersection(br.index)) == 0     # 但日期完全不相交

    assert compute_information_ratio(sr, br) == (None, None)


def test_compute_metrics_disjoint_index_ir_is_none():
    """data.performance.compute_metrics 对「等长但日期不相交」的基准 → IR 为 None。

    这条同时证明旧的 ``len(benchmark_returns) == len(daily_returns)`` 守卫已被移除：
    旧实现会因长度相等而算出非 None 的数值。
    """
    n = 30
    rng = np.random.default_rng(5)
    rets = rng.normal(0.0005, 0.01, n)
    idx_a = pd.bdate_range("2022-01-03", periods=n)
    idx_b = pd.bdate_range("2023-01-03", periods=n)

    equity = pd.Series(100.0 * np.cumprod(1.0 + rets), index=idx_a, dtype=float)
    dr = equity.pct_change().dropna()                    # 长度 n-1
    bm = pd.Series(rets[:len(dr)], index=idx_b[:len(dr)], dtype=float)

    assert len(bm) == len(dr)                            # 等长：旧守卫放行

    metrics = compute_metrics(equity, daily_returns=dr, benchmark_returns=bm)
    assert metrics["information_ratio"] is None


def test_mismatched_length_lists_return_none():
    """非 Series 退化为按位置配对：长度不等 → (None, None)。"""
    assert compute_information_ratio([0.01, 0.02, 0.03], [0.01, 0.02]) == (None, None)


def test_asymmetric_duplicate_index_returns_none_without_raising():
    """非对称重复 index（两侧重复次数不同）→ 返回 (None, None)，**不抛异常**。

    改前：``index.intersection`` 后 ``.loc`` 把同一日期展开成不同行数，
    减法广播失败 → ``ValueError: operands could not be broadcast together``。
    改后：入口先判 ``index.is_unique`` → 直接返回 (None, None)。
    """
    idx_s = pd.to_datetime(["2022-01-03", "2022-01-04", "2022-01-04", "2022-01-05"])
    idx_b = pd.to_datetime(["2022-01-03", "2022-01-04", "2022-01-05", "2022-01-05", "2022-01-05"])
    sr = pd.Series([0.010, 0.020, 0.021, 0.015], index=idx_s, dtype=float)
    br = pd.Series([0.005, 0.006, 0.004, 0.005, 0.003], index=idx_b, dtype=float)

    assert not sr.index.is_unique and not br.index.is_unique
    # 交集 {03,04,05} 上 .loc 展开：sr → 4 行，br → 5 行（不对称）→ 旧实现减法广播失败
    common = sr.index.intersection(br.index)
    assert len(sr.loc[common]) != len(br.loc[common])

    ir, te = compute_information_ratio(sr, br)          # 改前此处抛 ValueError
    assert (ir, te) == (None, None)


def test_symmetric_duplicate_index_returns_none():
    """对称重复 index（两侧重复次数相同）同样返回 (None, None)（配对语义仍多义）。"""
    idx = pd.to_datetime(["2022-01-03", "2022-01-04", "2022-01-04", "2022-01-05"])
    sr = pd.Series([0.010, 0.020, 0.021, 0.015], index=idx, dtype=float)
    br = pd.Series([0.005, 0.006, 0.007, 0.004], index=idx, dtype=float)

    assert not sr.index.is_unique and not br.index.is_unique

    assert compute_information_ratio(sr, br) == (None, None)


def test_insufficient_and_zero_vol_samples():
    """有效样本 <2 / 零波动（TE 非有限或 < 容差）→ (None, None)。"""
    assert compute_information_ratio([0.01], [0.0]) == (None, None)
    # active 恒为常数 → std=0 → (None, None)
    assert compute_information_ratio([0.01, 0.01, 0.01], [0.0, 0.0, 0.0]) == (None, None)


# ══════════════════════ 5. 跨模块同源 ══════════════════════

def test_cross_module_same_ir_source():
    """data.performance.compute_metrics 与 analysis.metrics.compute_benchmark_metrics
    在同一份数据（同一 index）上给出的 IR 严格相等。

    ⚠️ performance 层按既定输出契约 round(...,2)，analysis 层返回未取整值 —— 二者
    由同一公共入口产出，故 ``metrics["information_ratio"] == round(cbm.IR, 2)`` 严格成立。
    """
    n = 60
    rng = np.random.default_rng(11)
    idx = pd.bdate_range("2022-01-03", periods=n)
    rets_p = rng.normal(0.0006, 0.012, n)
    rets_b = rng.normal(0.0003, 0.010, n)
    equity = pd.Series(1.0e6 * np.cumprod(1.0 + rets_p), index=idx, dtype=float)
    bm_close = pd.Series(4000.0 * np.cumprod(1.0 + rets_b), index=idx, dtype=float)

    # 完全复刻 compute_benchmark_metrics 内部的基准收益构造，消除浮点末位差异
    bm_equity = 1.0e6 * (bm_close / bm_close.iloc[0])
    dr = equity.pct_change().dropna()
    bm_ret = bm_equity.pct_change().dropna()

    metrics = compute_metrics(equity, daily_returns=dr, benchmark_returns=bm_ret)
    cbm = compute_benchmark_metrics(equity, bm_close, initial_cash=1.0e6)
    assert cbm is not None and cbm.information_ratio is not None
    assert metrics["information_ratio"] is not None

    # 严格相等（performance 层取整到 2 位，属既定契约）
    assert metrics["information_ratio"] == round(cbm.information_ratio, 2)

    # 二者同源于公共入口：直接调入口得同一 (IR, TE)
    raw_ir, raw_te = compute_information_ratio(dr, bm_ret)
    assert cbm.information_ratio == raw_ir
    assert cbm.tracking_error == raw_te


# ══════════════════════ 6. 源码级防回退守卫 ══════════════════════

_GAURD_ROOT = Path(__file__).resolve().parent.parent
_SKIP_DIRS = {".git", "__pycache__", ".workbuddy", ".venv", "venv", "node_modules"}
_SKIP_PREFIX = ("tests/",)

# 回退写法（作用于「去注释 + lower 归一」后的源码）：
#   ① ir_mean / ir_std                     —— 旧 data/performance.py 的 IR 公式
#   ② excess_annual / tracking_error       —— 旧 analysis/metrics.py 的 IR 公式
#   ③ diff.std() 紧邻除法                   —— 旧的跟踪误差分母手写形态
_FORBIDDEN_RE = (
    re.compile(r"ir_mean\s*/\s*ir_std"),
    re.compile(r"excess_annual\s*/\s*tracking_error"),
    re.compile(r"diff\s*\.\s*std\s*\(\s*\)[\s\S]{0,120}?/"),
)


def _strip_comments(src: str) -> str:
    """用 tokenize 去掉注释 token（保留字符串与代码）。

    ⚠️ 必须用 ``"\\n".join(...)`` 重组 token 串——用 ``" ".join`` 会破坏换行/锚点，
    使正则失配（上一轮踩过的坑）。
    """
    out = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type == tokenize.COMMENT:
                continue
            out.append(tok.string)
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return src
    return "\n".join(out)


def _has_forbidden(src: str) -> bool:
    """源码是否含任一「手写 IR 公式」回退写法（去注释 + lower 归一后判定）。"""
    norm = _strip_comments(src).lower()
    return any(pat.search(norm) for pat in _FORBIDDEN_RE)


def _repo_files() -> list[Path]:
    """动态收集全仓待扫的 ``*.py``（排除目录/前缀见模块常量）。"""
    files: list[Path] = []
    for p in _GAURD_ROOT.rglob("*.py"):
        rel = p.relative_to(_GAURD_ROOT).as_posix()
        if any(part in _SKIP_DIRS for part in p.parts):
            continue
        if any(rel.startswith(pre) for pre in _SKIP_PREFIX):
            continue
        files.append(p)
    return files


def _scan_files(paths) -> list[str]:
    """返回命中回退写法的文件路径列表。"""
    hits = []
    for p in paths:
        p = Path(p)
        try:
            src = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if _has_forbidden(src):
            hits.append(str(p))
    return hits


def test_no_handwritten_ir_formula():
    """全仓（除 tests/ 与缓存）不得再手写 IR 公式，必须走公共入口。"""
    hits = _scan_files(_repo_files())
    assert hits == [], (
        "以下文件仍手写信息比率公式（口径回退）：\n  " + "\n  ".join(hits)
        + "\n修法：改用 analysis.metrics.compute_information_ratio(...)。"
    )


def test_guard_scan_covers_enough_files():
    """守卫扫描范围不能静默为空：实际扫到的 .py 文件数须达下限。"""
    files = _repo_files()
    assert len(files) >= 30, (
        f"守卫仅扫到 {len(files)} 个 .py 文件（应 >=30），疑似路径漂移或 rglob 失效"
    )


def test_guard_has_falsification_power(tmp_path):
    """证伪：三种回退写法必须全部被命中（否则守卫是空操作）。"""
    variants = {
        "ir_mean_over_ir_std":
            "information_ratio = ir_mean / ir_std * np.sqrt(252)\n",
        "excess_annual_over_te":
            "information_ratio = excess_annual / tracking_error\n",
        "diff_std_adjacent_division":
            "tracking_error = diff.std() / len(diff)\n",
    }
    for name, src in variants.items():
        f = tmp_path / f"{name}.py"
        f.write_text(src, encoding="utf-8")
        assert _has_forbidden(src), f"守卫失能（纯文本判定）：{name} 未被检出"
        assert _scan_files([f]) == [str(f)], f"守卫失能（文件扫描）：{name} 未被检出"


def test_strip_comments_preserves_newlines_for_regex():
    """护栏：_strip_comments 用 '\\n' 重组（非空格）——注释移除且 token 间保留换行，
    使 ``\\s*`` 类正则仍可跨 token 匹配到 ``diff.std()``。"""
    src = "value = diff.std()  # 注释\nx = 1\n"
    stripped = _strip_comments(src)
    assert "注释" not in stripped                              # 注释已剥离
    assert re.search(r"diff\s*\.\s*std\s*\(\s*\)", stripped.lower())
    assert stripped.count("\n") >= 2                           # 换行分隔（非空格拼接）


def test_allowed_usages_not_flagged():
    """合法用法不得误报（公共入口调用 / 结果键 / 注释说明）。"""
    allowed = {
        "entry_call": "information_ratio, tracking_error = compute_information_ratio(a, b)\n",
        "metrics_key": '"information_ratio": round(information_ratio, 2),\n',
        "comment": "# 旧写法 ir_mean / ir_std 已废弃\n",
    }
    for name, src in allowed.items():
        assert not _has_forbidden(src), f"误报：合法用法 {name} 被判为回退"
