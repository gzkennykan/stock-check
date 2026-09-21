"""顶层定义重名遮蔽护栏（通用防回归）。

背景：2026-09-21 曾因 data/factors.py 同时存在
    def compute_trend_score(end_date)   # K 线趋势因子，compute_composite_ranking 的输入
    def compute_trend_score(df)         # 用户态「顺势分」
两个同名顶层函数，Python 后定义者胜出，导致 compute_composite_ranking 把字符串 end_date
当 df 传入而崩溃（AttributeError: 'str' object has no attribute 'index'）。
当时的 72 个测试全绿 —— 因为没有任何一个测试真的调用 compute_composite_ranking，
这类 bug 完全藏在测试盲区里。所以用 AST 做**结构性**护栏，与测试覆盖无关。

覆盖范围：全仓第一方代码（根目录 *.py + data/ tabs/ ui/ analysis/ backtest/ tools/），
共 ~87 个模块。同名遮蔽不只发生在 data/ —— 任何模块都可能中，所以扫全仓。
"""
import ast
import pathlib

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_PACKAGES = ["data", "tabs", "ui", "analysis", "backtest", "tools"]
_SKIP_PARTS = {"__pycache__", ".venv", "data_cache", "node_modules", ".git", "tests"}

_DEF_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _iter_targets():
    """产出所有需要检查的第一方模块路径。"""
    yield from sorted(_ROOT.glob("*.py"))
    for pkg in _PACKAGES:
        base = _ROOT / pkg
        if base.is_dir():
            yield from sorted(base.rglob("*.py"))


def _duplicate_defs(src: str, filename: str):
    """返回该源码中重复的顶层定义名列表（含函数与类）。"""
    tree = ast.parse(src, filename=filename)
    names = [n.name for n in tree.body if isinstance(n, _DEF_NODES)]
    return sorted({n for n in names if names.count(n) > 1})


def test_guard_detects_a_synthetic_duplicate():
    """证伪型自检：护栏必须能抓到人为制造的重复定义。

    没有这条，护栏可能因路径写错/解析异常而变成永远通过的空操作 —— 那种
    「绿灯」比没有护栏更危险。
    """
    src = "def foo():\n    pass\n\n\ndef foo():\n    pass\n"
    assert _duplicate_defs(src, "<synthetic>") == ["foo"], "护栏未能识别出人为重复定义"
    # 类与函数的同名冲突同样应被抓到
    src2 = "class Bar:\n    pass\n\n\ndef Bar():\n    pass\n"
    assert _duplicate_defs(src2, "<synthetic>") == ["Bar"], "护栏未识别 类/函数 同名冲突"


def test_no_duplicate_top_level_defs():
    """全仓第一方模块内不得存在重复的顶层 def/class 名。"""
    duplicates = []
    scanned = 0
    for p in _iter_targets():
        if set(p.parts) & _SKIP_PARTS:
            continue
        scanned += 1
        try:
            src = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:  # 读不了就报出来，不静默跳过
            duplicates.append(f"{p.relative_to(_ROOT)} :: 无法读取：{exc}")
            continue
        dup = _duplicate_defs(src, str(p))
        if dup:
            duplicates.append(f"{p.relative_to(_ROOT)} :: 顶层定义重复 {dup}")

    assert scanned > 50, f"只扫到 {scanned} 个模块，扫描范围疑似失效（应 > 50）"
    assert not duplicates, "发现重复顶层定义（同名遮蔽隐患）：\n" + "\n".join(duplicates)
