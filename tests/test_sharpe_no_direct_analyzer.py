"""源码级防回退守卫：禁止再直读 backtrader 的 SharpeRatio 分析器。

改造后，夏普必须只经公共入口 ``analysis.metrics.compute_sharpe`` 计算；任何源文件
里再出现「直读 SharpeRatio 分析器」的写法都视为回退，立即变红。

守卫要点（对应 QA 发现的 F-B 两处漏洞）：
  1. **大小写归一**：backtrader 规范写法是 ``bt.analyzers.SharpeRatio``（大写 S/R），
     旧 token 全小写会漏。现先 ``.lower()`` 再匹配，``bt.analyzers.SharpeRatio`` /
     ``analyzers.sharpe`` / ``sharperatio`` / ``SharpeRatio`` 全部命中。
  2. **组合旁路**：``getbyname('sharpe').get_analysis()``、``getattr(bt.analyzers,
     'Sharpe'+'Ratio')`` 这类不含字面 token 的写法，用额外正则兜住。
  3. **扫描范围扩到全仓** ``*.py``（排除 ``.git`` / ``__pycache__`` / ``.workbuddy`` /
     ``tests/`` / ``backtest/analyzer.py``），不再局限于 4 个硬编码文件——否则新增第 5
     个直读文件会逃逸，而本改造的目标恰是「全库单一入口」。

**去注释**：``bt.analyzers.SharpeRatio`` 出现在**注释里**（如 ``backtest/engine.py`` 的
说明、``backtest/analyzer.py`` 的清单）属预期，不应报红；故匹配前先用 ``tokenize``
剥掉注释 token。注意 ``_name='sharpe'`` 是合法的分析器命名，不属回退，归一后亦不误报。
"""
import io
import re
import tokenize
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent

# 排除目录：第三方/缓存/工作区
_SKIP_DIRS = {".git", "__pycache__", ".workbuddy", ".venv", "venv", "node_modules"}
# 排除文件：其注释里保留 bt.analyzers.SharpeRatio 说明，属预期例外
_SKIP_REL = {"backtest/analyzer.py"}
# 排除前缀：守卫文件自身含 token 字面量
_SKIP_PREFIX = ("tests/",)

# 回退写法的正则（作用于「去注释 + 小写归一」后的源码）：
#   ① analyzers.<sharpe|sharperatio>     —— 直读分析器属性 / 规范类名
#   ② sharperatio                        —— 裸类名或历史键名
#   ③ getbyname('sharpe')                —— 按名取分析器
#   ④ 'sharpe' + 'ratio'                 —— 拼接旁路（getattr(...) 场景）
_FORBIDDEN_RE = (
    re.compile(r"analyzers\s*\.\s*(?:sharpe|sharperatio)\b"),
    re.compile(r"sharperatio"),
    re.compile(r"getbyname\s*\(\s*['\"]sharpe['\"]"),
    re.compile(r"['\"]sharpe['\"]\s*\+\s*['\"]ratio['\"]"),
)


def _strip_comments(src: str) -> str:
    """用 tokenize 移除注释 token（保留字符串与代码）。

    无法解析时退回原文，绝不抛异常（宁可略微保守，也不中断守卫）。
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
    """源码是否含任一「直读 SharpeRatio」回退写法（大小写归一 + 去注释后判定）。"""
    norm = _strip_comments(src).lower()
    return any(pat.search(norm) for pat in _FORBIDDEN_RE)


def _repo_files() -> list[Path]:
    """动态收集全仓待扫的 ``*.py``（排除目录/文件/前缀见模块常量）。"""
    files: list[Path] = []
    for p in _ROOT.rglob("*.py"):
        rel = p.relative_to(_ROOT).as_posix()
        if any(part in _SKIP_DIRS for part in p.parts):
            continue
        if rel in _SKIP_REL or any(rel.startswith(pre) for pre in _SKIP_PREFIX):
            continue
        files.append(p)
    return files


def _scan_files(paths) -> list[str]:
    """返回命中回退写法的文件（相对路径）列表。"""
    hits = []
    for p in paths:
        p = Path(p)
        try:
            src = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if _has_forbidden(src):
            hits.append(p.relative_to(_ROOT).as_posix()
                        if _ROOT in p.parents or p.parent == _ROOT else str(p))
    return hits


def test_no_direct_sharpe_analyzer_access():
    """全仓（除约定排除项）不得再出现直读 SharpeRatio 分析器的写法。"""
    hits = _scan_files(_repo_files())
    assert hits == [], (
        "以下文件仍直读 backtrader SharpeRatio 分析器（口径回退）：\n  "
        + "\n  ".join(hits)
        + "\n修法：改用 analysis.metrics.compute_sharpe(...)。"
    )


def test_scan_covers_enough_files():
    """守卫扫描范围不能静默为空：实际扫到的 .py 文件数须达下限。"""
    files = _repo_files()
    assert len(files) >= 30, (
        f"守卫仅扫到 {len(files)} 个 .py 文件（应 ≥30），疑似路径漂移或 rglob 失效"
    )


def test_guard_has_falsification_power(tmp_path):
    """证伪：5 种回退写法（含 QA 实测的两种旁路）必须全部被命中。"""
    variants = {
        # 规范类名注册（QA：旧 token 全小写 → 漏）
        "canonical_clsname":
            "cerebro.addanalyzer(bt.analyzers.SharpeRatio, _name='sharpe')\n",
        # 组合旁路第二步（QA：无任何字面 token → 漏）
        "two_step_combo":
            "list(cerebro.getbyname('sharpe').get_analysis().values())[0]\n",
        # 拼接旁路（QA：getattr 动态拼类名 → 漏）
        "getattr_concat":
            "cls = getattr(bt.analyzers, 'Sharpe'+'Ratio')\n",
        # 历史小写属性直读
        "lower_attr":
            "s = strat.analyzers.sharpe.get_analysis()\n",
        # 裸类名导入
        "bare_class_import":
            "from backtrader.analyzers import SharpeRatio\n",
    }
    for name, src in variants.items():
        f = tmp_path / f"{name}.py"
        f.write_text(src, encoding="utf-8")
        assert _has_forbidden(src), f"守卫失能（纯文本判定）：{name} 未被检出"
        assert _scan_files([f]) == [str(f)], f"守卫失能（文件扫描）：{name} 未被检出"


def test_allowed_usages_not_flagged():
    """合法用法不得误报（大小写归一后的假阳性回归）。"""
    allowed = {
        "keyword_name": "_name='sharpe'\n",                       # 分析器命名
        "result_key": 'x = result.get("sharpe") or 0\n',          # 引擎统一值的消费
        "metrics_dict_key": '"sharpe": round(sharpe, 2),\n',      # 结果字典键
        "comment_reference": "# 不再使用 bt.analyzers.SharpeRatio\n",  # 注释说明
        "display_text": 'st.metric("Sharpe 比率", "N/A")\n',
    }
    for name, src in allowed.items():
        assert not _has_forbidden(src), f"误报：合法用法 {name} 被判为回退"


def test_analyzer_py_is_allowed_exception():
    """backtest/analyzer.py 在排除清单内：其注释保留 SharpeRatio 说明，属预期。"""
    assert "backtest/analyzer.py" in _SKIP_REL
