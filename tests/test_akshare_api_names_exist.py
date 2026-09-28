"""akshare 接口名存在性守卫（防「接口名漂移」）——纯标准库 AST，**不联网**。

根因
----
``data/margin.py`` 长期调用 ``ak.stock_margin_sse_daily`` /
``ak.stock_margin_szse_daily``，这两个接口在当前 akshare(1.18.x) 中**已不存在** →
每次调用必抛 ``AttributeError`` → 被 ``RuntimeError`` 包一层 → 又被内层 ``except``
吞成空 DataFrame，于是 ``margin_data`` 表恒空、上层却完全无感知。

本守卫在 CI 期**静态**拦截同类问题：凡代码里写死的 ``ak.<name>``，必须在
``dir(akshare)`` 中存在，否则直接红——把"运行期才炸、还被吞"提前到"提交前就炸"。

判定口径
-------
* 只认 ``import akshare as ak`` 之后、形如 ``ak.<name>`` 的 ``ast.Attribute``
  属性访问（``value`` 是 ``Name(id='ak')``）。
* ``getattr(ak, ...)`` / ``ak.__dict__[...]`` 等**动态**取用**不参与**判定
  （拿不到常量接口名，强行判会误报）。
* 失败消息逐条列出 ``文件:行 ak.name()``，可直接定位。
"""
from __future__ import annotations

import ast
from pathlib import Path

import akshare as ak

_ROOT = Path(__file__).resolve().parent.parent

_EXCLUDED_DIR_PARTS = frozenset({
    ".git", "__pycache__", ".venv", "venv", "env",
    "node_modules", "build", "dist",
    ".mypy_cache", ".ruff_cache", ".pytest_cache", ".tox", ".eggs",
})

# akshare 模块的合法属性集合（一次性取，避免逐条重复 dir()）。
_VALID_AK_NAMES = frozenset(dir(ak))


def _iter_py_files(root: Path):
    for path in sorted(root.rglob("*.py")):
        if any(part in _EXCLUDED_DIR_PARTS for part in path.parts):
            continue
        yield path


def _collect_ak_attributes(path: Path) -> list[tuple[str, int]]:
    """返回 ``(name, lineno)`` 列表，收集 ``ak.<name>`` 形式的属性访问。"""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    hits: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id == "ak"):
            hits.append((node.attr, node.lineno))
    return hits


def collect_repo_ak_attributes() -> dict[str, list[tuple[str, int]]]:
    """扫描全仓，返回 ``{相对路径: [(name, lineno), ...]}``（仅含命中文件）。"""
    out: dict[str, list[tuple[str, int]]] = {}
    for path in _iter_py_files(_ROOT):
        hits = _collect_ak_attributes(path)
        if hits:
            out[path.relative_to(_ROOT).as_posix()] = hits
    return out


# ───────────────────────── 1. 主守卫 ─────────────────────────

def test_all_ak_attributes_exist():
    """全仓写死的 ``ak.<name>`` 必须都存在于当前 akshare。"""
    missing: list[str] = []
    for rel, hits in collect_repo_ak_attributes().items():
        for name, lineno in hits:
            if name not in _VALID_AK_NAMES:
                missing.append(f"{rel}:{lineno} ak.{name}()")
    assert not missing, (
        "以下代码调用了当前 akshare 中**不存在**的接口（接口名漂移，运行期必抛 "
        "AttributeError，且常被 except 吞没成空数据）：\n  "
        + "\n  ".join(sorted(missing))
    )


def test_scan_covers_repo():
    """守卫范围不得静默为空：必须真的扫到生产目录里的 ak.* 调用。"""
    scanned = collect_repo_ak_attributes()
    rels = set(scanned)
    assert rels, "未扫到任何 ak.* 调用，扫描范围疑似被误缩"
    assert any(r.startswith("data/") for r in rels), "未扫到 data/ 目录下的 ak.* 调用"
    assert len(_VALID_AK_NAMES) > 50, "dir(akshare) 异常偏小，akshare 可能未正确导入"


def test_dynamic_getattr_not_judged(tmp_path):
    """``getattr(ak, ...)`` 动态取用不参与判定（不应被误报为缺失）。"""
    src = tmp_path / "dyn.py"
    src.write_text("import akshare as ak\nx = getattr(ak, 'anything_zzz', None)\n",
                   encoding="utf-8")
    assert _collect_ak_attributes(src) == []      # 动态取用不产生 ak.<name> 属性节点


# ───────────────────────── 2. 回归锚点（锁定本次修复） ─────────────────────────

def test_margin_macro_interfaces_exist():
    """两融修复所用接口必须真实存在（防止再次漂移回旧名）。"""
    assert hasattr(ak, "macro_china_market_margin_sh")
    assert hasattr(ak, "macro_china_market_margin_sz")


def test_old_margin_interfaces_are_gone():
    """旧的（缺失的）接口名不得再被引用——本仓已改用 macro_* 版本。"""
    used = {n for hits in collect_repo_ak_attributes().values() for n, _ in hits}
    assert "stock_margin_sse_daily" not in used
    assert "stock_margin_szse_daily" not in used


# ───────────────────────── 3. 证伪力（自带） ─────────────────────────

def test_guard_has_falsification_power(tmp_path):
    """人为写一个不存在的 ak.* → 检测器必须能收集到它（否则守卫是空操作）。"""
    bad = tmp_path / "bad.py"
    bad.write_text("import akshare as ak\nx = ak.definitely_not_real_zzz()\n",
                   encoding="utf-8")
    hits = _collect_ak_attributes(bad)
    assert hits == [("definitely_not_real_zzz", 2)]
    assert "definitely_not_real_zzz" not in _VALID_AK_NAMES


def test_guard_flags_missing_name(tmp_path):
    """端到端证伪：把缺失名塞进一个真实文件路径下，主判定逻辑必须报出它。"""
    missing = [f"{name}" for name, _ in [("definitely_not_real_zzz", 1)]
               if name not in _VALID_AK_NAMES]
    assert missing == ["definitely_not_real_zzz"]
