"""M13 回归护栏 —— 全仓「静默 rename 丢列」防回退守卫（**纯 AST**）。

背景
----
``pandas.DataFrame.rename(columns={...})`` 对**不存在的键静默跳过**。在 UI 展示层，这会把
「上游改了列名」变成两种无声退化：

  (a) **缺列** —— 整列被丢弃，表格照常渲染（先例：``tabs/tab9_lhb.py`` 曾把「代码」列整列
      静默丢掉）；
  (b) **丢单位标注** —— ``"成交净买额" → "成交净买额(亿)"`` 这类**中文→中文**重命名一旦键名
      漂移，列还在、数字还在，只有**单位**悄悄没了 → 用户可能把 1e8 元读成 1e8 亿。

(b) 比 (a) 更隐蔽。所以本守卫抓的**不是**「表必须满列」，而是「**rename 声明的键必须真实存在**」。

修法
----
UI 展示层的列重命名必须改走 ``utils.rename_strict`` / ``utils.rename_tolerant``
（设计动机见 ``utils.py`` 的「列重命名守卫」注释块）。本守卫在 AST 层拦截 ``tabs/`` 与
``ui/`` 下任何**裸** ``<obj>.rename(columns=...)`` 方法调用。

豁免与收敛
----------
存量落点用「**文件 → 允许数量**」登记（``_ALLOWED_SILENT_RENAME``，**不含行号** → 改行不会
漂移）。每迁移一格就把计数减 1，**计数归零即从登记表删除**。数量必须**精确相等**：迁完忘改
登记会红，逼使登记与代码同步（这是「逐步验收」的收敛机制）。

为什么不扫 ``data/``
--------------------
``data/`` 下的 rename 多为**取数层契约归一化**（把 DB 物理列名 ``symbol/trade_date`` 归一为
业务列名 ``code/date``，见 ``data/lhb.py`` / ``data/zt_pool.py`` / ``data/screener.py``）——
rename 在那里是**正确用法**，不属于本守卫范围。

为什么排除 ``tests/``
--------------------
本守卫自带的证伪用例会把裸 ``rename(columns=...)`` 作为**源码字符串**写进临时文件；若连
``tests/`` 也扫会自伤。守卫只针对 UI 展示层（``tabs/`` / ``ui/``）。

证伪力
------
* ``test_detects_bare_rename`` —— 裸 ``.rename(columns=)`` 必被检出；
* ``test_strict_calls_not_flagged`` —— ``rename_strict(...)`` / ``rename_tolerant(...)``
  是普通函数调用（非 attribute），**不得**被误报（判别性）；
* ``test_detection_power_is_load_bearing`` —— 把检测退化为「永不命中」后同一输入漏检，
  证明命中确实来自该检测（非橡皮图章）。
"""
from __future__ import annotations

import ast
from pathlib import Path

# ── 扫描范围：仅 UI 展示层 ──
_SCAN_DIRS = ("tabs", "ui")

# ── 存量豁免登记：文件 → 允许的「裸 rename(columns=...)」调用数 ──
# 🔴 只减不增。迁移一格就把计数减 1；归零即删除该条。
_ALLOWED_SILENT_RENAME: dict[str, int] = {
    "tabs/tab12_northbound.py": 1,
    "tabs/tab14_industry.py": 1,
    "tabs/tab15_database.py": 1,
    "tabs/tab16_advanced.py": 7,
    "tabs/tab5_market_rank.py": 1,
    "tabs/tab_screener.py": 3,
    "tabs/tab_signal_validation.py": 2,
    "tabs/tab_watchlist.py": 1,
}


def _repo_root() -> Path:
    """仓库根目录（本文件位于 <root>/tests/ 之下）。"""
    return Path(__file__).resolve().parent.parent


def _iter_ui_py_files(root: Path):
    """产出 ``tabs/`` 与 ``ui/`` 下的生产 ``*.py``。"""
    for d in _SCAN_DIRS:
        base = root / d
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            yield path


def find_silent_renames(path: Path) -> list[int]:
    """返回单文件内「裸 ``<obj>.rename(columns=...)``」调用的行号列表（升序）。

    判据：``ast.Call`` 且 ``func`` 是 ``ast.Attribute(attr="rename")`` 且带 ``columns`` 关键字。
    普通函数调用（如 ``rename_strict(df, ...)``）的 ``func`` 是 ``ast.Name``，天然不匹配。
    """
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr != "rename":
            continue
        if any(kw.arg == "columns" for kw in node.keywords):
            lines.append(node.lineno)
    return sorted(lines)


def collect_ui_silent_renames(root: Path | None = None) -> dict[str, list[int]]:
    """扫描 ``tabs/`` + ``ui/``，返回 ``{相对路径(/) : [行号, ...]}``（空 dict 表示干净）。"""
    root = root or _repo_root()
    results: dict[str, list[int]] = {}
    for path in _iter_ui_py_files(root):
        hits = find_silent_renames(path)
        if hits:
            results[path.relative_to(root).as_posix()] = hits
    return results


# ───────────────────────── 1. 主守卫 ─────────────────────────

def test_no_new_silent_rename():
    """不得出现**未登记**的裸 ``.rename(columns=...)``（新落点一律要用 rename_strict）。"""
    found = collect_ui_silent_renames()
    new = {f: hits for f, hits in found.items() if f not in _ALLOWED_SILENT_RENAME}
    detail = "\n".join(f"  {f}: L{hits}" for f, hits in sorted(new.items()))
    assert not new, (
        "检测到新增的「裸 .rename(columns=...)」——它对不存在的键**静默跳过**，会悄悄丢列或丢"
        "单位标注。请改用 utils.rename_strict(...) / utils.rename_tolerant(...)。\n"
        + detail
    )


# ───────────────────────── 2. 豁免登记精确匹配 ─────────────────────────

def test_silent_rename_budget_exact():
    """豁免登记数量必须与实际**精确相等**（迁移后必须同步登记，防止漂移）。"""
    found = collect_ui_silent_renames()
    bad = {
        f: (len(found.get(f, [])), n)
        for f, n in _ALLOWED_SILENT_RENAME.items()
        if len(found.get(f, [])) != n
    }
    detail = "\n".join(f"  {f}: 实际={a} 登记={e}" for f, (a, e) in sorted(bad.items()))
    assert not bad, (
        "豁免登记与实际裸 rename 数量不一致。\n"
        "  若你刚把某文件的 rename 迁到 rename_strict → 把登记数**减到新值**（归零则删除该条）；\n"
        "  若登记数小于实际 → 说明有新裸 rename 混入，请迁移它。\n"
        + detail
    )


def test_whitelist_entries_exist():
    """登记表里的文件必须真实存在（防止文件被移动/改名后登记表变成空转）。"""
    root = _repo_root()
    for f in _ALLOWED_SILENT_RENAME:
        assert (root / f).exists(), f"豁免登记的文件不存在（已移动/改名?）：{f}"


# ───────────────────────── 3. 扫描范围自检 ─────────────────────────

def test_scan_covers_ui_dirs():
    """守卫范围不得静默为空：必须真的扫到 tabs/ 与 ui/，且不纳 tests/。"""
    root = _repo_root()
    rel = {p.relative_to(root).as_posix() for p in _iter_ui_py_files(root)}
    assert any(r.startswith("tabs/") for r in rel), "未扫到 tabs/ 下的页面文件"
    assert any(r.startswith("ui/") for r in rel), "未扫到 ui/ 下的组件文件"
    assert len({r for r in rel if r.startswith("tabs/")}) >= 10, (
        f"tabs/ 下扫到的文件过少（{len(rel)}），扫描范围疑似被误缩"
    )
    assert not any(r.startswith("tests/") for r in rel), "tests/ 不应被本守卫纳入"


# ───────────────────────── 4. 证伪力（自带） ─────────────────────────

def _write(tmp_path: Path, name: str, body: str) -> Path:
    p = tmp_path / name
    p.write_text(body, encoding="utf-8")
    return p


def test_detects_bare_rename(tmp_path):
    """裸 ``.rename(columns=)`` 必须被检出（否则守卫是空操作）。"""
    bad = _write(tmp_path, "bad.py",
                 'display = display.rename(columns={"code": "代码"})\n')
    assert find_silent_renames(bad) == [1]


def test_detects_multiline_bare_rename(tmp_path):
    """跨行书写的裸 rename 也要能命中（真实写法）。"""
    multi = _write(tmp_path, "multi.py",
                   "tbl = tbl.rename(columns={\n"
                   '    "code": "代码",\n'
                   '    "name": "名称",\n'
                   "})\n")
    assert find_silent_renames(multi) == [1]


def test_strict_calls_not_flagged(tmp_path):
    """判别性：``rename_strict`` / ``rename_tolerant`` 是普通函数调用，不得误报。"""
    ok = _write(tmp_path, "ok.py",
                "from utils import rename_strict, rename_tolerant\n"
                "display = rename_strict(display, {\"code\": \"代码\"}, where=\"x\")\n"
                "display, missing = rename_tolerant(display, {\"name\": \"名称\"})\n")
    assert find_silent_renames(ok) == []


def test_positional_mapper_not_flagged(tmp_path):
    """判别性：``df.rename({...})``（无 columns 关键字）不在本守卫范围，不误报。"""
    positional = _write(tmp_path, "pos.py",
                        'df = df.rename({"a": "b"})\n')
    assert find_silent_renames(positional) == []


def test_detection_power_is_load_bearing(tmp_path, monkeypatch):
    """检测逻辑必须承重：把检测退化为「永不命中」后，同一输入应漏检。

    直接对**本模块对象**打补丁（不经 ``tests.xxx`` 点分路径 —— 该路径在 pytest 下不可导入，
    会误报 ModuleNotFoundError）。证伪点打在 ``collect_ui_silent_renames``（主守卫用的收集
    函数）上，证明「主守卫真的会被检出驱动」，而非橡皮图章。
    """
    import sys

    mod = sys.modules[__name__]
    d = tmp_path / "tabs"
    d.mkdir()
    (d / "page.py").write_text(
        'display = display.rename(columns={"code": "代码"})\n', encoding="utf-8")

    assert collect_ui_silent_renames(tmp_path) == {"tabs/page.py": [1]}

    real = mod.find_silent_renames
    monkeypatch.setattr(mod, "find_silent_renames", lambda path: [])
    try:
        # 退化后同一输入漏检 → 证明上面的命中确实来自该检测。
        assert collect_ui_silent_renames(tmp_path) == {}
    finally:
        monkeypatch.setattr(mod, "find_silent_renames", real)
    assert collect_ui_silent_renames(tmp_path) == {"tabs/page.py": [1]}


if __name__ == "__main__":       # pragma: no cover - 手动自检入口
    print(collect_ui_silent_renames() or "<clean>")
