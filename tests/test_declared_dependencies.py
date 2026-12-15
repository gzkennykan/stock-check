# -*- coding: utf-8 -*-
"""部署守卫：仓库里 import 的每个第三方包都必须在依赖清单里声明。

🔴 为什么需要：2026-12-15 之前的 ``requirements.txt`` 只有 8 行，缺 backtrader /
optuna / plotly / lightgbm / schedule / plyer / requests / numpy 等 15+ 个真实依赖
—— 本机靠多年累积的环境能跑，换台机器 ``pip install -r requirements.txt`` 直接起不来。

证伪力：把 ``requirements.txt`` 里任一包删掉（如 ``plotly==6.7.0``），本用例立即红并
指名「import plotly 但未声明」。第三方 import 映射缺失（新包没登记）同样红。
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent

# import 名 → PyPI 发行名（仅别名需要登记；其余同名）
_IMPORT_TO_DIST = {
    "bs4": "beautifulsoup4",
    "pandas_ta": "pandas-ta",
    "py_mini_racer": "py-mini-racer",
    "talib": "ta-lib",
}

_SKIP_DIRS = {
    ".git", ".workbuddy", ".claude", "data_cache", "logs",
    "__pycache__", ".pytest_cache", ".ruff_cache", ".venv", "venv",
}


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _parse_requirements(path: Path) -> set[str]:
    names: set[str] = set()
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        m = re.match(r"^([A-Za-z0-9][A-Za-z0-9_.-]*)", line)
        if m:
            names.add(_norm(m.group(1)))
    return names


def _scan_imports() -> dict[str, set[str]]:
    """返回 {第三方 import 名: {引用文件相对路径}}。"""
    py_files = [
        p for p in _ROOT.rglob("*.py")
        if not any(part in _SKIP_DIRS for part in p.relative_to(_ROOT).parts)
    ]
    # 本仓库的 tools/ 是没有 __init__.py 的命名空间包，不能只认 __init__.py 目录
    local = {p.stem for p in py_files} | {
        p.name for p in _ROOT.iterdir()
        if p.is_dir() and p.name not in _SKIP_DIRS and not p.name.startswith(".")
    }
    stdlib = set(sys.stdlib_module_names)
    out: dict[str, set[str]] = {}
    for p in py_files:
        tree = ast.parse(p.read_text(encoding="utf-8", errors="ignore"))
        rel = str(p.relative_to(_ROOT))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                mods = [node.module.split(".")[0]]
            else:
                continue
            for mod in mods:
                if mod in stdlib or mod in local:
                    continue
                out.setdefault(mod, set()).add(rel)
    return out


def test_all_imported_packages_declared():
    core = _parse_requirements(_ROOT / "requirements.txt")
    optional = _parse_requirements(_ROOT / "requirements-optional.txt")
    dev = _parse_requirements(_ROOT / "requirements-dev.txt")
    assert core, "requirements.txt 解析为空"

    imports = _scan_imports()
    assert imports, "扫描不到任何第三方 import（扫描器坏了）"

    missing: list[str] = []
    for mod, files in sorted(imports.items()):
        dist = _norm(_IMPORT_TO_DIST.get(mod, mod))
        is_test_only = all(f.startswith("tests" + "\\") or f.startswith("tests/") for f in files)
        allowed = core | optional | (dev if is_test_only else set())
        if dist not in allowed:
            missing.append(f"{mod} (→{dist}) 被 {', '.join(sorted(files)[:3])} import")
    assert not missing, "依赖清单漏声明：\n" + "\n".join(missing)


def test_requirement_files_include_core():
    """optional / dev 依赖必须通过 ``-r requirements.txt`` 带上核心依赖（单一口径）。"""
    for fn in ("requirements-optional.txt", "requirements-dev.txt"):
        text = (_ROOT / fn).read_text(encoding="utf-8")
        assert "-r requirements.txt" in text, f"{fn} 未包含 -r requirements.txt"
