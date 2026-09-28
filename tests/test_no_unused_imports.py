"""M5-B 回归护栏 —— 全仓「未使用 import」防回退守卫（**纯 AST**）。

背景
----
M5-B 用 ``ruff check --select F401 --fix`` 一次性清掉了全仓 81 处未使用 import
（118 处 F401 中的 81 处；余下 37 处全部落在 6 个 ``__init__.py``，属包级 re-export，
按用户拍板「保持现状」）。本文件是该清理的**防回退守卫**：以后任何人（或任何工具）
再往任意模块塞入未使用的 import，CI 必须先在此变红。

为什么是纯 AST（而非 ruff）
-------------------------
* 生产/测试环境未必装了 ruff；用标准库 ``ast`` 保证守卫在任何 Python 3.10+ 下可跑。
* 语义完全自持：不 import 被测模块、不执行任何业务代码，只做静态读取，零副作用。

扫描范围与豁免
-------------
* 扫描：仓库根下所有 ``*.py``（生产代码 + ``tests/`` + ``tools/``），跳过
  ``__pycache__`` / ``.git`` / 虚拟环境 / 构建产物等目录。
* 豁免 4 类（**每类都必须真实生效**，见文末证伪力测试）：

  1. ``__init__.py``：包级 re-export 是「导入即对外契约」，绑定名必然"未被引用"，
     但这是**故意**的接口暴露，不算未使用（用户拍板保持现状）。
  2. ``from __future__ import ...``：语言特性开关，天然无绑定引用。
  3. 行内含 ``# noqa`` 的 import：显式豁免标记
     （如 ``data/candlestick.py`` 的 ``import talib  # noqa: F401``，探测 TA-Lib C 库）。
  4. 位于 ``try`` 块体内、且该 ``try`` 捕获 ``ImportError`` / ``ModuleNotFoundError``
     的 import：可选的「依赖探测」导入（靠 import 本身的副作用探测，不绑定引用）。

判定口径
-------
对每条**未豁免**的 import，收集它绑定的名字（``as`` 别名优先，其次顶层名）；
若该名字在模块内**从未被引用**——未出现在任何 ``ast.Name``、``__all__`` 条目、
或**注解位置**的字符串常量里——即判为「未使用 import」。

⚠️ 只对「注解位置」的字符串做宽松解析（覆盖字符串化的类型注解），**不**扫描任意
docstring / 普通字符串，以免 docstring 里提到某个名字就把它"洗白"。

证伪力
------
本文件自带 ``test_guard_has_falsification_power`` 系列：写入未使用 import 必须被检出，
且 ``noqa`` / ``try-except`` 两类豁免必须"去掉豁免就会被抓到"（证明豁免不是无脑放行）。
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

# ───────────────────────── 常量 ─────────────────────────

# 被视为「依赖探测」而豁免的异常名。
_IMPORT_ERROR_NAMES = frozenset({"ImportError", "ModuleNotFoundError"})

# 遍历时跳过的目录（含这些路径段的 .py 一律不扫）。
_EXCLUDED_DIR_PARTS = frozenset({
    ".git", "__pycache__", ".venv", "venv", "env",
    "node_modules", "build", "dist",
    ".mypy_cache", ".ruff_cache", ".pytest_cache", ".tox", ".eggs",
})

_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# 真正的 noqa 标记形如 ``# noqa`` / ``#noqa`` / ``# noqa: F401``；
# 必须紧跟 ``#``，以免把普通注释里出现的「noqa」字样误当豁免（否则会漏检）。
_NOQA_RE = re.compile(r"#\s*noqa\b")


# ───────────────────────── 工具 ─────────────────────────

def _repo_root() -> Path:
    """仓库根目录（本文件位于 <root>/tests/ 之下）。"""
    return Path(__file__).resolve().parent.parent


def _iter_py_files(root: Path):
    """产出仓库内所有受检 ``*.py``（排除 ``__init__.py`` 与忽略目录）。"""
    for path in sorted(root.rglob("*.py")):
        if path.name == "__init__.py":
            continue
        if any(part in _EXCLUDED_DIR_PARTS for part in path.parts):
            continue
        yield path


def _handler_catches_import_error(handler: ast.ExceptHandler) -> bool:
    """该 except handler 是否可能捕获 ImportError / ModuleNotFoundError。"""
    exc_type = handler.type
    if exc_type is None:                       # 裸 ``except:`` 也吞 ImportError
        return True
    if isinstance(exc_type, ast.Name):
        return exc_type.id in _IMPORT_ERROR_NAMES
    if isinstance(exc_type, ast.Tuple):
        return any(
            isinstance(e, ast.Name) and e.id in _IMPORT_ERROR_NAMES
            for e in exc_type.elts
        )
    return False


def _bound_names(node) -> list[str] | None:
    """返回 import 语句绑定的名字列表；``from __future__`` 返回 ``None``（豁免）。"""
    if isinstance(node, ast.Import):
        # ``import a.b.c`` 绑定顶层名 ``a``；``import x as y`` 绑定 ``y``。
        return [a.asname or a.name.split(".")[0] for a in node.names]
    if isinstance(node, ast.ImportFrom):
        if node.module == "__future__":
            return None
        names: list[str] = []
        for a in node.names:
            if a.name == "*":                  # 星号导入无法静态分析，跳过
                continue
            names.append(a.asname or a.name)
        return names
    raise TypeError(f"not an import node: {type(node)!r}")


def _collect_imports(tree: ast.AST) -> list[tuple[ast.AST, bool]]:
    """收集所有 import 节点，附「是否处于 ImportError-探测 try 体内」标记。

    [M5-C 修复] 旧版用「只判 node 的子节点」的递归 ``_walk``：调用方以**语句本身**
    为 ``node`` 传入（如 try 体逐语句遍历）时，``ast.iter_child_nodes(Import)`` 只产出
    ``alias``，于是「try / else / finally 体内的**直接语句** import」**从未被采集**——
    既造成漏报盲区，也使「依赖探测」豁免对最常见形态（``try: import x except ImportError:``）
    形同未实现。现改为带**作用域计数**的 ``NodeVisitor``，凡词法上位于捕获 ImportError 的
    ``try`` 体内的 import 一律计数 > 0（含嵌套）；``else`` / ``finally`` / handler 体
    一律不加计数（非探测语义）。
    """
    found: list[tuple[ast.AST, bool]] = []

    class _ImportCollector(ast.NodeVisitor):
        """作用域计数 visitor：进入「探测 try 体」计数 +1，离开 -1。"""

        def __init__(self) -> None:
            self.in_import_try = 0

        def _visit_try(self, node) -> None:
            flagged = bool(node.handlers) and any(
                _handler_catches_import_error(h) for h in node.handlers
            )
            if flagged:
                self.in_import_try += 1
            for stmt in node.body:                    # try 体 → 计数 +1（若探测）
                self.visit(stmt)
            if flagged:
                self.in_import_try -= 1
            for h in node.handlers:                   # except 体 → 不加计数（不传染）
                self.visit(h)
            for stmt in getattr(node, "orelse", []):      # else 体 → 不加计数
                self.visit(stmt)
            for stmt in getattr(node, "finalbody", []):   # finally 体 → 不加计数
                self.visit(stmt)

        def visit_Try(self, node) -> None:            # ast.NodeVisitor 约定的驼峰入口
            self._visit_try(node)

        def visit_Import(self, node) -> None:
            found.append((node, self.in_import_try > 0))

        def visit_ImportFrom(self, node) -> None:
            found.append((node, self.in_import_try > 0))

    if hasattr(ast, "TryStar"):                       # 兼容 ``except*``（3.11+）
        _ImportCollector.visit_TryStar = _ImportCollector._visit_try

    _ImportCollector().visit(tree)
    return found


def _has_noqa(node: ast.AST, lines: list[str]) -> bool:
    """import 语句跨越的物理行中是否出现真正的 ``# noqa`` 标记。"""
    start = getattr(node, "lineno", 1)
    end = getattr(node, "end_lineno", None) or start
    return any(_NOQA_RE.search(lines[i - 1]) for i in range(start, end + 1))


def _referenced_names(tree: ast.AST) -> set[str]:
    """收集模块内"被引用"的名字集合（Name 节点 + __all__ + 注解字符串）。"""
    used: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            used.add(node.id)

    # __all__ = [...] 里的字符串条目等价于"被导出" → 视为被引用。
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            is_all = any(
                isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets
            )
            if is_all and isinstance(node.value, (ast.List, ast.Tuple, ast.Set)):
                for elt in node.value.elts:
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                        used.add(elt.value)

    # 注解位置的字符串常量（字符串化类型注解）→ 抽出标识符视为被引用。
    for node in ast.walk(tree):
        ann = None
        if isinstance(node, ast.arg):
            ann = node.annotation
        elif isinstance(node, ast.AnnAssign):
            ann = node.annotation
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            ann = node.returns
        if ann is None:
            continue
        for sub in ast.walk(ann):
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                used.update(_IDENT_RE.findall(sub.value))

    return used


def find_unused_imports(path: Path) -> list[str]:
    """返回单文件内「未使用 import」的 ``"name:line"`` 描述列表。"""
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    lines = source.splitlines()
    used = _referenced_names(tree)

    problems: list[str] = []
    for node, in_import_try in _collect_imports(tree):
        if in_import_try:                      # 豁免 ④：依赖探测 try
            continue
        if _has_noqa(node, lines):             # 豁免 ③：noqa
            continue
        names = _bound_names(node)             # 豁免 ②：__future__ → None
        if names is None:
            continue
        for name in names:
            if name not in used:
                problems.append(f"{name}:{node.lineno}")
    return problems


def collect_repo_unused_imports() -> dict[str, list[str]]:
    """扫描全仓，返回 ``{相对路径: [未使用 import 描述, ...]}``（空 dict 表示干净）。"""
    root = _repo_root()
    results: dict[str, list[str]] = {}
    for path in _iter_py_files(root):
        problems = find_unused_imports(path)
        if problems:
            results[path.relative_to(root).as_posix()] = problems
    return results


# ───────────────────────── 1. 主守卫 ─────────────────────────

def test_no_unused_imports_in_repo():
    """全仓不得存在未使用 import（4 类豁免除外）。"""
    results = collect_repo_unused_imports()
    assert results == {}, (
        "检测到未使用 import（应删除，或按 noqa / try-except 探测 / __init__ re-export "
        "显式豁免）：\n" + _format_results(results)
    )


def _format_results(results: dict[str, list[str]]) -> str:
    return "\n".join(
        f"  {rel}: {', '.join(probs)}" for rel, probs in sorted(results.items())
    )


# ───────────────────────── 2. 扫描范围自检 ─────────────────────────

def test_scan_covers_repo():
    """守卫范围不得静默为空：必须真的扫到生产 / tests / tools 三类目录。"""
    root = _repo_root()
    rel = {p.relative_to(root).as_posix() for p in _iter_py_files(root)}
    assert len(rel) >= 50, f"扫到的 .py 文件过少（{len(rel)}），扫描范围疑似被误缩"
    assert any(r.startswith("tabs/") for r in rel), "未扫到 tabs/ 生产模块"
    assert any(r.startswith("data/") for r in rel), "未扫到 data/ 生产模块"
    assert any(r.startswith("tests/") for r in rel), "未扫到 tests/ 测试目录"


def test_init_files_are_skipped():
    """``__init__.py`` 一律跳过（包级 re-export 保持现状）。"""
    root = _repo_root()
    scanned = {p.name for p in _iter_py_files(root)}
    assert "__init__.py" not in scanned


# ───────────────────────── 3. 证伪力（自带） ─────────────────────────

def _write(tmp_path: Path, name: str, body: str) -> Path:
    p = tmp_path / name
    p.write_text(body, encoding="utf-8")
    return p


def test_guard_has_falsification_power_unused(tmp_path):
    """裸的未使用 import → 必须被检出（否则守卫是空操作）。"""
    bad = _write(tmp_path, "bad.py", "import os\nimport sys\n\nprint(os.getcwd())\n")
    assert find_unused_imports(bad) == ["sys:2"]


def test_guard_detects_unused_in_from_import(tmp_path):
    """``from x import a, b`` 中仅 ``a`` 被用 → 只点名 ``b``。"""
    bad = _write(tmp_path, "bad2.py", "from collections import OrderedDict, defaultdict\n"
                                     "d = defaultdict(list)\n")
    assert find_unused_imports(bad) == ["OrderedDict:1"]


def test_guard_counts_aliases_and_all(tmp_path):
    """``as`` 别名按别名判定；``__all__`` 条目视为被引用。"""
    ok = _write(tmp_path, "ok_alias.py",
                "import numpy as np\n"
                "__all__ = ['np']\n"
                "x = np.array([1])\n")
    assert find_unused_imports(ok) == []


def test_guard_counts_string_annotation(tmp_path):
    """字符串化类型注解里的名字视为被引用（避免误报 TYPE_CHECKING 导入）。"""
    ok = _write(tmp_path, "ok_annot.py",
                "from typing import TYPE_CHECKING\n"
                "if TYPE_CHECKING:\n"
                "    from decimal import Decimal\n\n"
                "def f(x: 'Decimal') -> 'Decimal':\n"
                "    return x\n")
    assert find_unused_imports(ok) == []


def test_exemption_noqa_is_load_bearing(tmp_path):
    """noqa 豁免必须真实生效：去掉 noqa 后同一 import 立刻被检出。"""
    keep = _write(tmp_path, "keep.py", "import talib  # noqa: F401\n")
    assert find_unused_imports(keep) == []          # 有 noqa → 放行

    strip = _write(tmp_path, "strip.py", "import talib\n")
    assert find_unused_imports(strip) == ["talib:1"]  # 去 noqa → 抓到


def test_noqa_requires_hash_marker(tmp_path):
    """注释里只是「提到」noqa 一词（无 ``#`` 标记）→ 不算豁免，仍须被检出。"""
    word_only = _write(tmp_path, "word_only.py",
                       "import talib  # 这里只是提到 noqa 这个词，并非豁免标记\n")
    assert find_unused_imports(word_only) == ["talib:1"]

    marker = _write(tmp_path, "marker.py", "import talib  #noqa\n")
    assert find_unused_imports(marker) == []        # ``#noqa``（无空格）也应放行


def test_import_probe_try_exemption_discriminates(tmp_path):
    """try/except ImportError 豁免必须**承重且精确**：只有捕获 ImportError 的 try 体豁免。

    判别性用例（关键，防橡皮图章）：**非** ImportError 处理器 / ``else`` 体 /
    ``finally`` 体 / handler 体内 的未使用 import **必须被抓到**——否则删掉豁免逻辑
    本测试照样全绿，又沦为"无法失败"的橡皮图章（M5-C 修复的正是此类缺陷）。
    """
    cases = [
        # ── 捕获 ImportError 家族 → 豁免（try 体内直接 import） ──
        ("try 体 + except ImportError",
         "try:\n    import talib\nexcept ImportError:\n    pass\n", []),
        ("try 体 + except ModuleNotFoundError",
         "try:\n    import talib\nexcept ModuleNotFoundError:\n    pass\n", []),
        ("try 体 + except (ValueError, ImportError)",
         "try:\n    import talib\nexcept (ValueError, ImportError):\n    pass\n", []),
        # ── 判别性：不吞 ImportError 的处理器 → 不得豁免 ──
        ("try 体 + except ValueError（不可能吞 ImportError）",
         "try:\n    import talib\nexcept ValueError:\n    pass\n", ["talib:2"]),
        ("try 体 + except Exception（不可能吞 ImportError）",
         "try:\n    import talib\nexcept Exception:\n    pass\n", ["talib:2"]),
        # ── 判别性：else 体直接 import → 非探测语义，不得豁免 ──
        ("else 体直接 import",
         "try:\n    import os\nexcept ImportError:\n    pass\nelse:\n    import shutil\n",
         ["shutil:6"]),
        # ── 判别性：finally 体直接 import → 不得豁免（且无 handler 时 try 体也不豁免） ──
        ("finally 体直接 import",
         "try:\n    import os\nfinally:\n    import shutil\n", ["os:2", "shutil:4"]),
        # ── try 体内**嵌套** import（如 if 内）仍应豁免 ──
        ("try 体内 if 嵌套 import（仍豁免）",
         "try:\n    if True:\n        import talib\nexcept ImportError:\n    pass\n", []),
        # ── 判别性：豁免不传染给 handler 体 ──
        ("except 处理器体内未使用 import（豁免不传染）",
         "try:\n    import os\nexcept ImportError:\n    import talib\n", ["talib:4"]),
    ]
    for idx, (label, body, expected) in enumerate(cases):
        target = _write(tmp_path, f"case_{idx}.py", body)
        got = find_unused_imports(target)
        assert got == expected, f"[{label}] 期望 {expected}，实得 {got}\n源码:\n{body}"


def test_import_probe_try_exemption_outside_try(tmp_path):
    """移出 try 后同一 import 必须被检出（补充覆盖：非 try 顶层的裸 import）。"""
    outside = _write(tmp_path, "probe_out.py", "import talib\n")
    assert find_unused_imports(outside) == ["talib:1"]


def test_future_import_is_exempt(tmp_path):
    """``from __future__`` 天然无引用，必须豁免。"""
    ok = _write(tmp_path, "ok_future.py",
                "from __future__ import annotations\n\nx: int = 1\n")
    assert find_unused_imports(ok) == []


if __name__ == "__main__":       # pragma: no cover - 手动自检入口
    print(_format_results(collect_repo_unused_imports()) or "<clean>")
