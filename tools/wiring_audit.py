"""接线完整性审计（Wiring Audit / **M0**）——「建好了，没接上」的常驻探测器。

定位
----
本工具是**探测器**（持续发现「建好了但没接上」），**不是清理器**：
它只报、不改，产出权威产物 ``tools/_wiring_audit_report.json`` 供 M5 清理主线消费。

检测项
------
- **WA-1** 建了表没写过（0 行表）—— 只读连库 ``information_schema.tables`` + 逐表 ``count(*)``；
  库被占用（WinError 32 / "being used by another process"）时精确捕获 → 标 ``SKIPPED (db locked)``，
  既不算 pass 也不算 fail（本仓既有约定）。
- **WA-2** 建了函数没调过（0 引用顶层 def）—— AST 扫描，多信号合并 + 三档分级
  （``definitely-dead`` / ``maybe-dead`` / 已引用）。**只对 definitely-dead 报警**。
- **WA-3** 建了入口没传参（形参恒缺省）—— 三条件与门：默认值字面量 ``None`` +
  函数体内有 ``is None`` / ``is not None`` 分支 + 全仓**活调用点**均未提供该实参。
  ⚠️ 调用点归属**必须做 import 解析**（``from X import y`` / ``import X as Y``）：同名函数
  （如 ``analysis.metrics.compute_metrics`` 与 ``data.performance.compute_metrics``）绝不能混池；
  解析不确定的调用点**一律当 unknown**（降级 level=maybe），**绝不**当 provided。
- **WA-4** 建了组件没铺（落地率）—— 只报**代理指标与计数**（组件引用数 vs 裸 ``st.*`` 调用数），
  **不做**「恒显 N/A」的静态证明，仅给非确定性提示。
- **WA-5** 建了常量没采用（字面量复现）—— 读 ``config.TRADING_DAYS_PER_YEAR``，
  在 AST ``Constant`` 节点中找同值；**只列不改**，按三类语义分组（guard / sql / annualize）。
- **WA-6**（可选，P2）—— **NOT IMPLEMENTED**（见 ``NOT_IMPLEMENTED_CHECKS``）：本版未实现
  「接线后无声失效」（``except Exception: pass``）检测，故不出现在 ``checks_present``，
  调用 ``--only WA-6`` 会报错退出（rc=2）。避免 ``checks_present`` 造成误导。

退出码（rc）
------------
- ``0`` 无新增命中
- ``1`` 有新增命中（**仅** ``--fail-on-new`` 时）
- ``2`` 审计自身错误（根路径错、库非锁异常、白名单条目缺 ``reason``、未知检查项）

⚠️ 本仓 pytest 退出码**不可信**（沙箱拦临时目录清理 → 假 rc=1）。因此本审计**不靠进程 rc
下结论**，权威结论一律看 ``tools/_wiring_audit_report.json``。

用法
----
    python -m tools.wiring_audit --format console
    python -m tools.wiring_audit --only WA-3
    python -m tools.wiring_audit --show-maybe
    python -m tools.wiring_audit --update-baseline
    python -m tools.wiring_audit --format json --fail-on-new
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# ─────────────────────────────── 常量 ───────────────────────────────
DEFAULT_DB = "data_cache/stock_system.duckdb"
DEFAULT_WHITELIST = "tools/wiring_audit_whitelist.json"
DEFAULT_BASELINE = "tools/wiring_audit_baseline.json"
REPORT_RELPATH = "tools/_wiring_audit_report.json"

# 已实现的检查项
ALL_CHECKS = ("WA-1", "WA-2", "WA-3", "WA-4", "WA-5")
# 设计稿标 optional/P2、本版**未实现**的检查项（显式登记，避免 checks_present 误导）
NOT_IMPLEMENTED_CHECKS = ("WA-6",)

# WA-3 是否启用 import 解析（**证伪力单测**的开关：关掉它 = 退化为裸名字混池）。
ENABLE_IMPORT_RESOLUTION = True

# 扫描时跳过的目录片段（虚拟环境 / 缓存 / 数据 / VCS）
SKIP_PARTS = {
    "__pycache__", ".venv", "venv", "env", "data_cache", "node_modules",
    ".git", ".idea", ".mypy_cache", ".pytest_cache", ".ruff_cache",
}

# 下界（防「什么都没扫到」）。当前实测：py 文件 ~125、表 21。
PY_FILES_FLOOR = 60
TABLES_FLOOR = 21

# 基线单调下界：``--update-baseline`` 不得把基线刷到下界以下。
# 作用：拦「**分析器故障**（WA-2/WA-3 扫不到任何东西）→ 基线被刷空 → 守卫静默失效」，
#       **不是**拦正常改善（基线变小 = 问题变少 = 好事，应予通过）。
# 实测（2026-09-28，M5-D 第二批后）：WA-1 = 0、WA-2 = 22、WA-3 = 15、WA-5 = 0 → 基线总量 37。
# 保守下界取 25（低于实测，容忍后续正常清理带来的净减少；仍能在分析器崩溃（→0）时拦住）。
BASELINE_FLOOR = 25

# config 常量名（WA-5 的目标值来源）
_MAGIC_CONST_NAME = "TRADING_DAYS_PER_YEAR"

# WA-4 追踪的目标组件（组件名 -> 定义所在相对路径）
_TRACKED_COMPONENTS = {"page_header": "ui/components.py"}
# WA-4 统计的裸 st.* 调用（「建了组件没铺」的对照信号）
_BARE_ST_CALLS = (
    "dataframe", "metric", "markdown", "title", "subheader", "caption",
    "plotly_chart", "columns", "expander", "radio", "button", "tabs", "container",
)

# 白名单分组 -> 条目主键字段
_WHITELIST_GROUPS = {
    "expected_empty_tables": "name",
    "dead_function_allow": "key",
    "never_passed_allow": "key",
    "adoption_exempt": "key",
    "magic_constant_allow": "key",
}


class AuditConfigError(Exception):
    """审计自身的配置 / 运行错误 → rc=2。"""


# ─────────────────────────────── 数据结构 ───────────────────────────────


@dataclass
class _Mod:
    """已解析的第一方模块。"""

    rel: str
    path: Path
    is_test: bool
    tree: ast.Module
    source_lines: list[str]
    name_loads: set[str] = field(default_factory=set)
    attr_names: set[str] = field(default_factory=set)
    strings: list[str] = field(default_factory=list)
    all_names: set[str] = field(default_factory=set)
    docstring_ids: set[int] = field(default_factory=set)
    dynamic_getattr: bool = False
    top_def_names: set[str] = field(default_factory=set)
    # import 表：本地名 -> (点分模块名, 原始符号名)
    import_from: dict[str, tuple[str, str]] = field(default_factory=dict)
    # import 表：本地名 -> 点分模块名
    import_module: dict[str, str] = field(default_factory=dict)
    star_import: bool = False
    relative_import: bool = False


@dataclass
class _Def:
    """顶层 def / class。"""

    rel: str
    name: str
    lineno: int
    end_lineno: int
    decorated: bool
    is_class: bool


# ─────────────────────────────── AST 工具 ───────────────────────────────


def _word_re(name: str) -> re.Pattern[str]:
    """词边界匹配（不用裸子串，避免几乎每个名字都命中）。"""
    return re.compile(r"(?<![0-9A-Za-z_])" + re.escape(name) + r"(?![0-9A-Za-z_])")


def _docstring_const_ids(tree: ast.AST) -> set[int]:
    """返回所有 docstring（模块/函数/类首个 str 常量）节点的 ``id()`` 集合。"""
    ids: set[int] = set()

    def visit(node: ast.AST) -> None:
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr):
                val = body[0].value
                if isinstance(val, ast.Constant) and isinstance(val.value, str):
                    ids.add(id(val))
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(tree)
    return ids


def _is_dynamic_getattr(call: ast.Call) -> bool:
    """``getattr(x, <非字面量>)`` —— 动态反射，令可靠性存疑。"""
    func = call.func
    if not (isinstance(func, ast.Name) and func.id == "getattr"):
        return False
    if len(call.args) < 2:
        return False
    return not (isinstance(call.args[1], ast.Constant) and isinstance(call.args[1].value, str))


def _parse(path: Path) -> ast.Module:
    src = path.read_text(encoding="utf-8")
    return ast.parse(src, filename=str(path))


def _dotted(rel: str) -> str:
    """相对路径 -> 点分模块名（``data/performance.py`` -> ``data.performance``）。"""
    if rel.endswith("__init__.py"):
        core = rel[: -len("__init__.py")].rstrip("/")
    else:
        core = rel[:-3] if rel.endswith(".py") else rel
    return core.replace("/", ".")


def _build_import_tables(
    tree: ast.Module,
) -> tuple[dict[str, tuple[str, str]], dict[str, str], bool, bool]:
    """解析模块级 import，返回 (from 表, import 表, star_import, relative_import)。"""
    import_from: dict[str, tuple[str, str]] = {}
    import_module: dict[str, str] = {}
    star_import = False
    relative_import = False
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                relative_import = True
                continue
            mod = node.module
            if not mod:
                continue
            for alias in node.names:
                if alias.name == "*":
                    star_import = True
                else:
                    local = alias.asname or alias.name
                    import_from[local] = (mod, alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                import_module[local] = alias.name
    return import_from, import_module, star_import, relative_import


def _load_modules(root: Path) -> tuple[list[_Mod], list[str]]:
    """扫描 root 下所有第一方 ``.py``，返回 (模块列表, 解析错误列表)。"""
    modules: list[_Mod] = []
    parse_errors: list[str] = []
    for path in sorted(root.rglob("*.py")):
        if set(path.parts) & SKIP_PARTS:
            continue
        try:
            tree = _parse(path)
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError, SyntaxError) as exc:
            parse_errors.append(f"{path}: {exc}")
            continue
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:
            rel = path.as_posix()
        mod = _Mod(
            rel=rel,
            path=path,
            is_test=("tests" in path.relative_to(root).parts),
            tree=tree,
            source_lines=lines,
        )
        doc_ids = _docstring_const_ids(tree)
        mod.docstring_ids = doc_ids
        mod.top_def_names = {
            n.name for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        }
        mod.import_from, mod.import_module, mod.star_import, mod.relative_import = \
            _build_import_tables(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                mod.name_loads.add(node.id)
            elif isinstance(node, ast.Attribute):
                mod.attr_names.add(node.attr)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                if id(node) not in doc_ids:
                    mod.strings.append(node.value)
            elif isinstance(node, ast.JoinedStr):
                for part in node.values:
                    if isinstance(part, ast.Constant) and isinstance(part.value, str):
                        mod.strings.append(part.value)
            elif isinstance(node, ast.Call) and _is_dynamic_getattr(node):
                mod.dynamic_getattr = True
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and tgt.id == "__all__":
                        if isinstance(node.value, (ast.List, ast.Tuple)):
                            for elt in node.value.elts:
                                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                                    mod.all_names.add(elt.value)
        modules.append(mod)
    return modules, parse_errors


def _iter_top_defs(mod: _Mod) -> list[_Def]:
    """产出模块顶层的函数 / 类定义。"""
    out: list[_Def] = []
    for node in mod.tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.append(_Def(
                rel=mod.rel,
                name=node.name,
                lineno=node.lineno,
                end_lineno=getattr(node, "end_lineno", node.lineno) or node.lineno,
                decorated=bool(node.decorator_list),
                is_class=isinstance(node, ast.ClassDef),
            ))
    return out


# ─────────────────────────────── WA-2 分析 ───────────────────────────────


@dataclass
class _SymbolAnalysis:
    """全仓符号引用分析结果（WA-2 的核心）。"""

    findings: list[dict] = field(default_factory=list)   # 全部（含 live），带 level
    dead_defs: list[_Def] = field(default_factory=list)  # definitely-dead


def _analyze_symbols(modules: list[_Mod]) -> _SymbolAnalysis:
    """收集全仓符号引用信号，对每个生产顶层 def 分级。"""
    prod_mods = [m for m in modules if not m.is_test]
    test_mods = [m for m in modules if m.is_test]

    prod_names: set[str] = set()
    prod_attrs: set[str] = set()
    for m in prod_mods:
        prod_names |= m.name_loads
        prod_attrs |= m.attr_names
    test_names: set[str] = set()
    for m in test_mods:
        test_names |= m.name_loads

    all_strings: list[str] = [s for m in modules for s in m.strings]

    analysis = _SymbolAnalysis()
    for mod in prod_mods:
        for d in _iter_top_defs(mod):
            n = d.name
            prod_ref = int(n in prod_names) + int(n in prod_attrs)
            test_ref = int(n in test_names)
            is_dunder = n.startswith("__") and n.endswith("__")

            if prod_ref > 0:
                level, reason = "live", "生产代码引用"
            elif test_ref > 0:
                level, reason = "maybe", "仅测试引用 (test-only)"
            elif n in mod.all_names:
                level, reason = "maybe", "经 __all__ 导出"
            elif is_dunder:
                level, reason = "maybe", "dunder 特殊名"
            elif d.decorated:
                level, reason = "maybe", "被装饰器注册"
            elif mod.dynamic_getattr:
                level, reason = "maybe", "模块含动态 getattr（可靠性存疑）"
            elif _string_signal(n, all_strings):
                level, reason = "maybe", "出现在字符串字面量（可能被动态引用）"
            else:
                level, reason = "definitely", "无任何引用信号（生产/测试/字符串/装饰器）"

            key = f"WA-2:{d.rel}:{n}"
            analysis.findings.append({
                "key": key, "file": d.rel, "symbol": n,
                "line": d.lineno, "level": level, "reason": reason,
            })
            if level == "definitely":
                analysis.dead_defs.append(d)
    return analysis


def _string_signal(name: str, all_strings: list[str]) -> bool:
    """函数名是否作为**词**出现在任一非 docstring 字符串字面量中。"""
    rx = _word_re(name)
    return any(rx.search(s) for s in all_strings)


# ─────────────────────────────── WA-1 ───────────────────────────────


def _is_lock_error(msg: str) -> bool:
    """识别「库被占用」类错误（区别于库损坏等非锁异常）。"""
    low = msg.lower()
    hints = (
        "being used by another process",
        "winerror 32",
        "could not set lock",
        "conflicting lock",
        "the process cannot access the file",
        "cannot open file",
        "lock on file",
    )
    return any(h in low for h in hints)


def run_wa1(root: Path, db_path: Path, whitelist: dict) -> dict:
    """WA-1：只读连库找 0 行表。"""
    out: dict = {"status": "ok", "message": "", "tables": [], "empty": [],
                 "findings": [], "whitelisted": []}
    empty_allow = {e["name"]: e for e in whitelist.get("expected_empty_tables", [])}
    try:
        import duckdb  # 延迟导入，避免无库环境 import 期失败
    except Exception as exc:  # pragma: no cover - 环境缺 duckdb
        out["status"] = "skipped"
        out["message"] = f"SKIPPED (duckdb 不可用: {exc})"
        return out

    if not Path(db_path).exists():
        out["status"] = "skipped"
        out["message"] = f"SKIPPED (db 不存在: {db_path})"
        return out

    try:
        con = duckdb.connect(str(db_path), read_only=True)
    except Exception as exc:
        if _is_lock_error(str(exc)):
            out["status"] = "skipped"
            out["message"] = "SKIPPED (db locked)"
            return out
        raise AuditConfigError(f"无法打开数据库（非锁异常）：{exc}") from exc

    try:
        rows = con.execute(
            "select table_name from information_schema.tables "
            "where table_schema='main' order by table_name"
        ).fetchall()
        out["tables"] = [r[0] for r in rows]
        for t in out["tables"]:
            cnt = con.execute(f'select count(*) from "{t}"').fetchone()[0]
            if cnt != 0:
                continue
            out["empty"].append(t)
            if t in empty_allow:
                out["whitelisted"].append({"table": t, "reason": empty_allow[t]["reason"]})
            else:
                out["findings"].append({"key": f"WA-1:{t}", "table": t, "rows": 0})
    finally:
        con.close()
    return out


# ─────────────────────────────── WA-3 ───────────────────────────────


def _param_layout(node: ast.FunctionDef | ast.AsyncFunctionDef) -> dict:
    """返回形参布局：位置名、仅关键字名、缺省映射、是否有 *args/**kwargs。"""
    a = node.args
    pos_names = [x.arg for x in (*a.posonlyargs, *a.args)]
    kwonly_names = [x.arg for x in a.kwonlyargs]
    defaults: dict[str, ast.AST] = {}
    if a.defaults:
        for name, dflt in zip(pos_names[-len(a.defaults):], a.defaults):
            defaults[name] = dflt
    for name, dflt in zip(kwonly_names, a.kw_defaults):
        if dflt is not None:
            defaults[name] = dflt
    return {
        "pos_names": pos_names,
        "kwonly_names": kwonly_names,
        "defaults": defaults,
        "has_vararg": a.vararg is not None,
        "has_kwarg": a.kwarg is not None,
    }


def _none_branch_params(node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """函数体内参与 ``is None`` / ``is not None`` 比较的形参名集合。"""
    found: set[str] = set()
    for sub in ast.walk(node):
        if not isinstance(sub, ast.Compare):
            continue
        operands = [sub.left, *sub.comparators]
        if not any(isinstance(o, ast.Constant) and o.value is None for o in operands):
            continue
        for o in operands:
            if isinstance(o, ast.Name):
                found.add(o.id)
    return found


def _call_provides(call: ast.Call, pname: str, pindex: int | None) -> bool | None:
    """该调用点是否提供了形参 ``pname``：True/False，无法判定返回 None。"""
    for kw in call.keywords:
        if kw.arg is None:      # **mapping → 无法判定
            return None
        if kw.arg == pname:
            return True
    if any(isinstance(a, ast.Starred) for a in call.args):
        return None             # *args 解包 → 无法判定
    if pindex is not None and pindex < len(call.args):
        return True
    return False


def _bare_name(call: ast.Call) -> str | None:
    """``Call`` 的简单名：``f(...)`` -> f；``x.f(...)`` -> f；其余 None。"""
    f = call.func
    if isinstance(f, ast.Name):
        return f.id
    if isinstance(f, ast.Attribute):
        return f.attr
    return None


def _resolve_call(call: ast.Call, mod: _Mod, dot_to_rel: dict[str, str]) -> tuple[str, str] | None:
    """把调用点解析为 (定义模块 rel, 符号名)；解析不确定返回 None。"""
    f = call.func
    if isinstance(f, ast.Name):
        n = f.id
        if n in mod.import_from:
            dotted, orig = mod.import_from[n]
            rel = dot_to_rel.get(dotted)
            return (rel, orig) if rel else None
        if n in mod.top_def_names:
            return (mod.rel, n)
        return None                       # 可能是 star-import / 相对 import / 内置
    if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
        base = f.value.id
        if base in mod.import_module:
            rel = dot_to_rel.get(mod.import_module[base])
            return (rel, f.attr) if rel else None
        return None
    return None


@dataclass
class _CallIndex:
    """全仓调用点索引：裸名字 / 已解析 / 未解析（unknown）三种视图。"""

    bare: dict[str, list[tuple[_Mod, ast.Call, bool]]] = field(default_factory=dict)
    resolved: dict[tuple[str, str], list[tuple[_Mod, ast.Call, bool]]] = field(default_factory=dict)
    unknown: dict[str, list[tuple[_Mod, ast.Call, bool]]] = field(default_factory=dict)


def _collect_calls(modules: list[_Mod]) -> _CallIndex:
    """收集全仓 ``Call`` 节点，并按 import 表解析归属。"""
    dot_to_rel = {_dotted(m.rel): m.rel for m in modules}
    idx = _CallIndex()
    for mod in modules:
        for node in ast.walk(mod.tree):
            if not isinstance(node, ast.Call):
                continue
            bare = _bare_name(node)
            if bare is None:
                continue
            idx.bare.setdefault(bare, []).append((mod, node, True))
            resolved = _resolve_call(node, mod, dot_to_rel)
            if resolved is None:
                idx.unknown.setdefault(bare, []).append((mod, node, False))
            else:
                idx.resolved.setdefault(resolved, []).append((mod, node, True))
    return idx


def _dead_ranges(dead_defs: list[_Def]) -> dict[str, list[tuple[int, int]]]:
    """按文件归并 definitely-dead 函数的行号区间。"""
    out: dict[str, list[tuple[int, int]]] = {}
    for d in dead_defs:
        out.setdefault(d.rel, []).append((d.lineno, d.end_lineno))
    return out


def _in_dead(rel: str, lineno: int, ranges: dict[str, list[tuple[int, int]]]) -> bool:
    for start, end in ranges.get(rel, []):
        if start <= lineno <= end:
            return True
    return False


def run_wa3(modules: list[_Mod], dead_defs: list[_Def], whitelist: dict) -> dict:
    """WA-3：三条件与门找「形参恒缺省」（调用点按 import 表归属）。"""
    out: dict = {"status": "ok", "findings": [], "maybe": [], "suppressed": []}
    allow = {e["key"] for e in whitelist.get("never_passed_allow", [])}
    index = _collect_calls(modules)
    ranges = _dead_ranges(dead_defs)

    for mod in modules:
        if mod.is_test:
            continue
        for node in mod.tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            layout = _param_layout(node)
            none_params = _none_branch_params(node)
            unresolved = layout["has_kwarg"] or mod.dynamic_getattr

            for p in (*layout["pos_names"], *layout["kwonly_names"]):
                dflt = layout["defaults"].get(p)
                cond1 = isinstance(dflt, ast.Constant) and dflt.value is None
                if not cond1:
                    continue
                if p not in none_params:            # 条件②：证明它本应被用
                    continue
                pindex = layout["pos_names"].index(p) if p in layout["pos_names"] else None

                if ENABLE_IMPORT_RESOLUTION:
                    sites = (index.resolved.get((mod.rel, node.name), [])
                             + index.unknown.get(node.name, []))
                else:
                    # 证伪力开关：退化为「裸名字混池」（旧缺陷行为）
                    sites = index.bare.get(node.name, [])

                live: list[tuple[_Mod, ast.Call]] = []
                evidence: list[dict] = []
                unknown = False
                for cm, call, resolved in sites:
                    if resolved:
                        state = _call_provides(call, p, pindex)
                    else:
                        state = None                # 解析不确定 → 一律 unknown
                    provided = {True: "provided", False: "omitted", None: "unknown"}[state]
                    is_dead = _in_dead(cm.rel, call.lineno, ranges)
                    tag = "test" if cm.is_test else ("dead" if is_dead else "live")
                    evidence.append({"file": cm.rel, "line": call.lineno,
                                     "state": provided, "tag": tag})
                    if tag == "live":
                        live.append((cm, call))
                        if state is None:
                            unknown = True

                if not live:                        # 需至少一个活调用点，避免与 WA-2 死代码重叠
                    continue
                if any((_call_provides(c, p, pindex) is True) for _, c in live):
                    continue

                key = f"WA-3:{mod.rel}:{node.name}:{p}"
                finding = {
                    "key": key, "file": mod.rel, "func": node.name, "param": p,
                    "level": "maybe" if (unknown or unresolved) else "definitely",
                    "reason": ("存在无法判定的调用点（未解析 / **kwargs / *args）" if unknown
                               else ("模块/签名含动态反射（可靠性存疑）" if unresolved
                                     else "全部活调用点均未提供该实参")),
                    "call_sites": evidence,
                }
                if key in allow:
                    out["suppressed"].append(finding)
                elif finding["level"] == "definitely":
                    out["findings"].append(finding)
                else:
                    out["maybe"].append(finding)
    return out


# ─────────────────────────────── WA-4 ───────────────────────────────


def run_wa4(modules: list[_Mod]) -> dict:
    """WA-4：只报代理指标（组件引用数 vs 裸 st.* 调用数）。"""
    prod = [m for m in modules if not m.is_test]
    components: dict[str, dict] = {}
    for comp, def_rel in _TRACKED_COMPONENTS.items():
        refs = sorted(m.rel for m in prod if comp in m.name_loads)
        components[comp] = {"defined_at": def_rel, "ref_count": len(refs), "ref_files": refs}

    bare: dict[str, int] = {c: 0 for c in _BARE_ST_CALLS}
    dataframe_files: list[str] = []
    for mod in prod:
        for node in ast.walk(mod.tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) \
                    and func.value.id == "st" and func.attr in bare:
                bare[func.attr] += 1
                if func.attr == "dataframe" and mod.rel not in dataframe_files:
                    dataframe_files.append(mod.rel)
    return {
        "status": "ok",
        "components": components,
        "bare_st_calls": bare,
        "bare_dataframe_files": sorted(dataframe_files),
        "note": ("代理指标，非确定性结论：本检查**不做**『恒显 N/A』的静态证明，"
                 "仅给出组件落地率与裸调用计数的对照信号。"),
    }


# ─────────────────────────────── WA-5 ───────────────────────────────


def _config_const_value(root: Path) -> int | None:
    """从 ``config.py`` AST 读取目标常量值（不 import，避免副作用）。"""
    cfg = root / "config.py"
    if not cfg.exists():
        return None
    tree = _parse(cfg)
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == _MAGIC_CONST_NAME:
                    if isinstance(node.value, ast.Constant) and isinstance(node.value.value, int):
                        return node.value.value
    return None


def run_wa5(root: Path, modules: list[_Mod], whitelist: dict) -> dict:
    """WA-5：硬编码常量复现（只列不改，按三类语义分组）。"""
    out: dict = {"status": "ok", "const_name": _MAGIC_CONST_NAME,
                 "const_value": None, "findings": [], "suppressed": []}
    value = _config_const_value(root)
    out["const_value"] = value
    if value is None:
        return out
    allow = {e["key"] for e in whitelist.get("magic_constant_allow", [])}
    num_re = re.compile(r"\b" + str(value) + r"\b")

    for mod in modules:
        if mod.is_test or mod.rel == "config.py":
            continue
        for node in ast.walk(mod.tree):
            if not isinstance(node, ast.Constant):
                continue
            if id(node) in mod.docstring_ids:
                continue
            line_no = node.lineno
            raw_line = mod.source_lines[line_no - 1] if line_no - 1 < len(mod.source_lines) else ""

            if isinstance(node.value, bool):
                continue
            if isinstance(node.value, int) and node.value == value:
                if "max(" in raw_line and re.search(r"1\s*/\s*" + str(value), raw_line):
                    cls = "guard"
                else:
                    cls = "annualize"
            elif isinstance(node.value, str) and num_re.search(node.value):
                cls = "sql"
            else:
                continue

            key = f"WA-5:{mod.rel}:{line_no}:{value}"
            finding = {"key": key, "file": mod.rel, "line": line_no,
                       "value": value, "class": cls, "snippet": raw_line.strip()[:120]}
            if key in allow:
                out["suppressed"].append(finding)
            else:
                out["findings"].append(finding)
    seen: set[str] = set()
    deduped: list[dict] = []
    for f in out["findings"]:
        if f["key"] in seen:
            continue
        seen.add(f["key"])
        deduped.append(f)
    out["findings"] = deduped
    return out


# ─────────────────────────────── 白名单 ───────────────────────────────


def load_whitelist(path: Path) -> dict:
    """加载并**强校验**白名单：每条目必须含非空 ``reason``，否则报错（rc=2）。"""
    if not Path(path).exists():
        return {k: [] for k in _WHITELIST_GROUPS}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AuditConfigError(f"白名单无法解析：{exc}") from exc
    if not isinstance(data, dict):
        raise AuditConfigError("白名单根节点必须是 JSON 对象")
    for group, primary in _WHITELIST_GROUPS.items():
        entries = data.get(group, [])
        if not isinstance(entries, list):
            raise AuditConfigError(f"白名单分组 '{group}' 必须是列表")
        for idx, entry in enumerate(entries):
            if not isinstance(entry, dict):
                raise AuditConfigError(f"白名单 '{group}[{idx}]' 必须是对象")
            if primary not in entry or not str(entry.get(primary, "")).strip():
                raise AuditConfigError(
                    f"白名单 '{group}[{idx}]' 缺少必填字段 '{primary}'")
            if not str(entry.get("reason", "")).strip():
                raise AuditConfigError(
                    f"白名单 '{group}[{idx}]'（{entry.get(primary)}）缺少必填 reason —— "
                    "没有 reason 的条目等同随手消音，审计拒绝加载")
    return {k: data.get(k, []) for k in _WHITELIST_GROUPS}


def empty_whitelist() -> dict:
    """返回全空白名单（供单测/依赖计算用）。"""
    return {k: [] for k in _WHITELIST_GROUPS}


# ─────────────────────────────── 编排 ───────────────────────────────


def _alarm_keys(report: dict, checks: tuple[str, ...]) -> set[str]:
    """从报告抽取「报警」key 全集（仅统计**本次请求**的检查项，供基线 diff）。"""
    keys: set[str] = set()
    if "WA-1" in checks:
        keys |= {f["key"] for f in report["WA-1"].get("findings", [])}
    if "WA-2" in checks:
        keys |= {f["key"] for f in report["WA-2"]["findings"] if f["level"] == "definitely"}
    if "WA-3" in checks:
        keys |= {f["key"] for f in report["WA-3"]["findings"]}
    if "WA-5" in checks:
        keys |= {f["key"] for f in report["WA-5"]["findings"]}
    return keys


def run_audit(root: Path, db_path: Path, checks: tuple[str, ...],
              whitelist: dict | None = None) -> dict:
    """核心审计（纯函数）：返回报告 dict。未请求的检查项标 ``status=not-run``。"""
    if whitelist is None:
        whitelist = empty_whitelist()
    root = Path(root)
    if not root.is_dir():
        raise AuditConfigError(f"根路径不存在：{root}")

    modules, parse_errors = _load_modules(root)
    analysis = _analyze_symbols(modules)

    report: dict = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "root": str(root),
        "checks": list(checks),
        "stats": {
            "py_files": len(modules),
            "parse_errors": parse_errors,
            "tables": None,
            "checks_present": sorted(checks),
            "implemented_checks": list(ALL_CHECKS),
            "not_implemented_checks": list(NOT_IMPLEMENTED_CHECKS),
        },
    }

    # WA-1（连库；库锁 → SKIPPED）
    if "WA-1" in checks:
        report["WA-1"] = run_wa1(root, db_path, whitelist)
        if report["WA-1"].get("status") == "ok":
            report["stats"]["tables"] = len(report["WA-1"]["tables"])
    else:
        report["WA-1"] = {"status": "not-run", "message": "not-run",
                          "tables": [], "empty": [], "findings": [], "whitelisted": []}

    # WA-2（**始终计算**，WA-3 依赖其 dead_defs；未请求时只登记 not-run，findings 不计入）
    dead_allow = {e["key"] for e in whitelist.get("dead_function_allow", [])}
    non_live = [f for f in analysis.findings if f["level"] != "live"]
    suppressed2 = [f for f in non_live if f["key"] in dead_allow]
    reported2 = [f for f in non_live if f["key"] not in dead_allow]
    wa2_requested = "WA-2" in checks
    report["WA-2"] = {
        "status": "ok" if wa2_requested else "not-run",
        "findings": [f for f in reported2 if f["level"] == "definitely"] if wa2_requested else [],
        "maybe": [f for f in reported2 if f["level"] == "maybe"] if wa2_requested else [],
        "suppressed": suppressed2 if wa2_requested else [],
        "total_defs": len(analysis.findings),
        "note": ("未请求，仅作 WA-3 依赖计算，未计入本次范围" if not wa2_requested else ""),
    }

    # WA-3
    report["WA-3"] = (run_wa3(modules, analysis.dead_defs, whitelist)
                      if "WA-3" in checks
                      else {"status": "not-run", "findings": [], "maybe": [], "suppressed": []})

    # WA-4
    report["WA-4"] = (run_wa4(modules) if "WA-4" in checks
                      else {"status": "not-run"})

    # WA-5
    report["WA-5"] = (run_wa5(root, modules, whitelist) if "WA-5" in checks
                      else {"status": "not-run", "const_name": _MAGIC_CONST_NAME,
                            "const_value": None, "findings": [], "suppressed": []})

    report["alarm_keys"] = sorted(_alarm_keys(report, checks))
    return report


# ─────────────────────────────── 基线 ───────────────────────────────


def _load_baseline(path: Path) -> set[str] | None:
    if not Path(path).exists():
        return None
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return set(data.get("keys", []))


def _write_baseline(path: Path, keys: set[str]) -> None:
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "count": len(keys),
        "keys": sorted(keys),
    }
    Path(path).write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                          encoding="utf-8")


# ─────────────────────────────── 输出 ───────────────────────────────


def _render_console(report: dict, new_keys: list[str], show_maybe: bool) -> str:
    checks = tuple(report["checks"])
    lines: list[str] = []
    st = report["stats"]
    lines.append("=== 接线完整性审计（Wiring Audit / M0）===")
    lines.append(f"  生成时间 : {report['generated_at']}")
    lines.append(f"  扫描     : {st['py_files']} 个 .py；解析错误 {len(st['parse_errors'])}；"
                 f"表数 {st['tables']}")
    lines.append(f"  本次范围 : {', '.join(report['checks'])}"
                 f"（未实现：{', '.join(st['not_implemented_checks']) or '无'}）")
    lines.append("")

    # WA-1
    if "WA-1" not in checks:
        lines.append("[WA-1] not-run (skipped)")
    else:
        wa1 = report["WA-1"]
        if wa1.get("status") == "skipped":
            lines.append(f"[WA-1] {wa1.get('message', 'SKIPPED')}")
        else:
            lines.append(f"[WA-1] 0 行表 {len(wa1['findings'])} 张"
                         f"（白名单豁免 {len(wa1['whitelisted'])}）")
            for f in wa1["findings"]:
                lines.append(f"    - {f['table']}  (rows=0)")
    lines.append("")

    # WA-2
    wa2 = report["WA-2"]
    if "WA-2" not in checks:
        lines.append("[WA-2] not-run（依赖计算，未计入本次范围）")
    else:
        lines.append(f"[WA-2] definitely-dead {len(wa2['findings'])} 个"
                     f"（maybe-dead {len(wa2['maybe'])}，白名单豁免 {len(wa2.get('suppressed', []))}，"
                     f"共顶层 def {wa2['total_defs']}）")
        for f in wa2["findings"]:
            lines.append(f"    ✗ {f['key']}   [{f['reason']}]")
        for f in wa2.get("suppressed", []):
            lines.append(f"    (白名单) {f['key']}")
        if show_maybe:
            for f in wa2["maybe"]:
                lines.append(f"    ? {f['key']}   [{f['reason']}]")
    lines.append("")

    # WA-3
    if "WA-3" not in checks:
        lines.append("[WA-3] not-run (skipped)")
    else:
        wa3 = report["WA-3"]
        lines.append(f"[WA-3] 恒缺省形参 {len(wa3['findings'])} 个"
                     f"（maybe {len(wa3.get('maybe', []))}，白名单豁免 {len(wa3.get('suppressed', []))}）")
        for f in wa3["findings"]:
            sites = ", ".join(f"{s['file']}:{s['line']}({s['state']})" for s in f["call_sites"])
            lines.append(f"    ✗ {f['key']}   [{f['reason']}]")
            lines.append(f"        调用点: {sites}")
        if show_maybe:
            for f in wa3.get("maybe", []):
                lines.append(f"    ? {f['key']}   [{f['reason']}]")
    lines.append("")

    # WA-4
    if "WA-4" not in checks:
        lines.append("[WA-4] not-run (skipped)")
    else:
        wa4 = report.get("WA-4") or {}
        lines.append("[WA-4] 组件落地率（代理指标，非确定性结论）")
        for comp, info in wa4.get("components", {}).items():
            lines.append(f"    - {comp}: 引用 {info['ref_count']} 处 "
                         f"(定义于 {info['defined_at']})")
        bare = wa4.get("bare_st_calls", {})
        bare_txt = ", ".join(f"st.{k}={v}" for k, v in bare.items() if v)
        lines.append(f"    - 裸调用: {bare_txt}")
        lines.append("    说明: " + wa4.get("note", ""))
    lines.append("")

    # WA-5
    if "WA-5" not in checks:
        lines.append("[WA-5] not-run (skipped)")
    else:
        wa5 = report["WA-5"]
        lines.append(f"[WA-5] 硬编码 {wa5['const_name']}={wa5['const_value']} "
                     f"命中 {len(wa5['findings'])} 处（只列不改，白名单豁免 "
                     f"{len(wa5.get('suppressed', []))}）")
        by_cls: dict[str, list[dict]] = {}
        for f in wa5["findings"]:
            by_cls.setdefault(f["class"], []).append(f)
        for cls in ("annualize", "guard", "sql"):
            for f in by_cls.get(cls, []):
                lines.append(f"    - [{cls}] {f['file']}:{f['line']}  {f['snippet']}")
    lines.append("")

    lines.append(f"── 新增命中（相对基线）: {len(new_keys)}")
    for k in new_keys:
        lines.append(f"    + {k}")
    return "\n".join(lines)


def _render_markdown(report: dict, new_keys: list[str]) -> str:
    checks = tuple(report["checks"])
    lines: list[str] = ["# 接线完整性审计报告（M0）", "",
                        f"- 生成时间：{report['generated_at']}",
                        f"- 扫描：{report['stats']['py_files']} 个 .py；"
                        f"表数 {report['stats']['tables']}",
                        f"- 本次范围：{', '.join(report['checks'])}", ""]

    if "WA-5" not in checks:
        lines += ["## WA-5 not-run (skipped)", ""]
    else:
        wa5 = report["WA-5"]
        lines += ["## WA-5 硬编码常量（按语义分组，只列不改）", ""]
        by_cls: dict[str, list[dict]] = {}
        for f in wa5["findings"]:
            by_cls.setdefault(f["class"], []).append(f)
        titles = {"annualize": "annualize（可替换为 TRADING_DAYS_PER_YEAR）",
                  "guard": "guard（下限守卫，不可替换）",
                  "sql": "sql（需参数绑定）"}
        for cls in ("annualize", "guard", "sql"):
            lines.append(f"### {titles[cls]}  （{len(by_cls.get(cls, []))} 处）")
            for f in by_cls.get(cls, []):
                lines.append(f"- `{f['file']}:{f['line']}` — `{f['snippet']}`")
            lines.append("")

    if "WA-2" not in checks:
        lines += ["## WA-2 not-run（依赖计算，未计入本次范围）", ""]
    else:
        lines += ["## WA-2 definitely-dead", ""]
        for f in report["WA-2"]["findings"]:
            lines.append(f"- `{f['key']}` — {f['reason']}")
        lines.append("")

    if "WA-3" not in checks:
        lines += ["## WA-3 not-run (skipped)", ""]
    else:
        lines += ["## WA-3 恒缺省形参", ""]
        for f in report["WA-3"]["findings"]:
            lines.append(f"- `{f['key']}` — {f['reason']}")
        lines.append("")

    if "WA-1" not in checks:
        lines += ["## WA-1 not-run (skipped)", ""]
    else:
        lines += ["## WA-1 0 行表", ""]
        for f in report["WA-1"].get("findings", []):
            lines.append(f"- `{f['table']}`")
        lines.append("")

    lines += ["## 新增命中（相对基线）", ""]
    for k in new_keys:
        lines.append(f"- `{k}`")
    return "\n".join(lines)


# ─────────────────────────────── CLI ───────────────────────────────


def _parse_checks(value: str) -> tuple[str, ...]:
    parts = tuple(p.strip().upper() for p in value.split(",") if p.strip())
    bad = [p for p in parts if p not in ALL_CHECKS]
    if bad:
        not_impl = [p for p in bad if p in NOT_IMPLEMENTED_CHECKS]
        hint = f"（{not_impl} 尚未实现，见 NOT_IMPLEMENTED_CHECKS）" if not_impl else ""
        raise AuditConfigError(f"未知检查项：{bad}{hint}（可选 {list(ALL_CHECKS)}）")
    return parts


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：返回 0 / 1 / 2。"""
    ap = argparse.ArgumentParser(description="接线完整性审计（M0，只读探测器）")
    ap.add_argument("--root", default=".", help="仓库根路径（默认当前目录）")
    ap.add_argument("--db", default=DEFAULT_DB, help="DuckDB 库路径（WA-1 只读）")
    ap.add_argument("--only", default=",".join(ALL_CHECKS),
                    help="只跑指定检查项，逗号分隔，如 WA-1,WA-2")
    ap.add_argument("--format", default="console", choices=["console", "json", "markdown"])
    ap.add_argument("--baseline", default=DEFAULT_BASELINE, help="基线文件路径")
    ap.add_argument("--whitelist", default=DEFAULT_WHITELIST, help="白名单文件路径")
    ap.add_argument("--update-baseline", action="store_true", help="写入全量命中为新基线")
    ap.add_argument("--allow-shrink", action="store_true", help="允许基线收缩（需显式）")
    ap.add_argument("--fail-on-new", action="store_true", help="有新增命中时 rc=1")
    ap.add_argument("--show-maybe", action="store_true", help="列出 maybe-dead 明细")
    args = ap.parse_args(argv)

    root = Path(args.root).resolve()
    db_path = (root / args.db) if not Path(args.db).is_absolute() else Path(args.db)
    whitelist_path = (root / args.whitelist) if not Path(args.whitelist).is_absolute() \
        else Path(args.whitelist)
    baseline_path = (root / args.baseline) if not Path(args.baseline).is_absolute() \
        else Path(args.baseline)

    try:
        whitelist = load_whitelist(whitelist_path)
        checks = _parse_checks(args.only)
        report = run_audit(root, db_path, checks, whitelist)
    except AuditConfigError as exc:
        print(f"[审计配置错误] {exc}", file=sys.stderr)
        return 2

    # 权威产物：无论何种 format 都落盘 JSON
    report_path = root / REPORT_RELPATH
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                           encoding="utf-8")

    current = set(report["alarm_keys"])
    baseline = _load_baseline(baseline_path)
    if baseline is None:
        baseline = set()
    new_keys = sorted(current - baseline)
    removed = sorted(baseline - current)

    if args.update_baseline:
        if removed and len(removed) > len(new_keys) and not args.allow_shrink:
            print(f"[拒绝更新] 疑似刷基线：删除 {len(removed)} > 新增 {len(new_keys)}。"
                  "如确需收缩，请加 --allow-shrink。", file=sys.stderr)
            return 2
        _write_baseline(baseline_path, current)
        print(f"[基线已更新] {baseline_path}  条目 {len(current)}"
              f"（新增 {len(new_keys)} / 删除 {len(removed)}）")
        for k in new_keys:
            print(f"    + {k}")
        for k in removed:
            print(f"    - {k}")
        print(f"  权威报告：{report_path}")
        return 0

    if args.format == "json":
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif args.format == "markdown":
        print(_render_markdown(report, new_keys))
    else:
        print(_render_console(report, new_keys, args.show_maybe))

    print(f"\n[权威产物] {report_path}")

    if args.fail_on_new and new_keys:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
