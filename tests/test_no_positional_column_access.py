"""M15-C —— DataFrame「位置取列」AST 守卫（``X.iloc[:, N]`` / ``X.iloc[:, [N, M]]``）。

背景 / 为什么必须有这个文件
----------------------------
``raw.iloc[:, N]`` 这类「按位置取列」在**上游列序变化时会静默取错列** ——
比明显崩溃更危险。实证案例（M15-B，``data/zt_pool.py``）：

* akshare 涨停池四函数列名一致：``0=序号 | 1=代码 | 2=_(占位) | 3=名称 | …``；
* 原实现有 ``raw.get("代码", raw.iloc[:, 0])`` 的兜底 —— 当前版本**永不触发**
  （上游总有该列名），但一旦触发就会**静默取错列**（``iloc[:,0]`` 是序号）；
* 同类问题在 ``data/lhb.py`` / ``data/industry.py`` / ``insert_margin_data``
  已按铁律 ㉙ 全部改为按列名 + 缺列响亮 raise（提交 ``21a264a`` 与 M15）。

本守卫把该铁律变成**机器可执行的回归防线**：仓库里再出现按位置取列即红。

守卫规则（精确设计，避免误伤；与 M15-D 独立扫描器逐字一致）
--------------------------------------------------------
* **命中** = ``X.iloc[...]`` 且 slice 是 ``ast.Tuple`` 且**第二元素**是
  ``ast.Constant(int)``（排除 bool）或元素全为 ``ast.Constant(int)`` 的
  ``ast.List``；
* **豁免** = iloc 的 receiver 是 ``.str.extract(...)`` 调用 —— 其返回值本就是
  单列 DataFrame，取第 0 列必要且安全（``data/lhb.py`` 有 3 处，故意保留）；
* **不拦** = ``iloc[-1]`` / ``iloc[0]``（取**行**）；``iloc[i, j]``（j 是 Name，
  静态不可判定，保守放过）；``iloc[:n, df.columns.get_loc("k")]``（按列名解析）。

证伪力映射（把下列实现改坏，对应断言必变红 —— 请勿删除这些用例）
----------------------------------------------------------------
* 把规则改成「永不命中」（如删掉 ``_is_int_literal`` 判定）
  → ``test_scanner_detects_positional_column_access`` 变红；
* 把规则改成「过度拦截」（如去掉 extract 豁免、或不看第二元素）
  → ``test_scanner_has_no_false_positives`` 变红；
* 生产/测试代码里新增 ``iloc[:, N]``
  → ``test_repo_has_no_positional_column_access`` 变红并列出全部位置。
"""
from __future__ import annotations

import ast
import os
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent

# 守卫覆盖范围：全部生产目录 + tests + 根目录散落 .py（M15-D 实测均零命中）。
_SCAN_DIRS = (
    "data", "tools", "ui", "analysis", "backtest",
    "strategies", "optimizer", "visualization", "tests",
)


# ───────────────────────────── 守卫核心（与 M15-D 扫描器同一规则） ─────────────────────────────

def _is_int_literal(node) -> bool:
    """第二元素是否是「列位置」：int 常量（排除 bool）或全 int 常量的 List。"""
    if isinstance(node, ast.Constant) and isinstance(node.value, int) \
            and not isinstance(node.value, bool):
        return True
    if isinstance(node, ast.List) and node.elts:
        return all(
            isinstance(e, ast.Constant) and isinstance(e.value, int)
            and not isinstance(e.value, bool)
            for e in node.elts
        )
    return False


def _is_extract_call(node) -> bool:
    """receiver 是否形如 ``....str.extract(...)``（其 iloc 取列安全，豁免）。"""
    if not isinstance(node, ast.Call):
        return False
    f = node.func
    return isinstance(f, ast.Attribute) and f.attr == "extract"


def find_positional_column_access(src: str):
    """返回 ``[(lineno, unparse(slice)), ...]``：按位置取列的全部位置。"""
    hits = []
    for node in ast.walk(ast.parse(src)):
        if not isinstance(node, ast.Subscript):
            continue
        val = node.value
        if not (isinstance(val, ast.Attribute) and val.attr == "iloc"):
            continue
        if _is_extract_call(val.value):          # str.extract(...).iloc[:, 0] → 豁免
            continue
        sl = node.slice
        if isinstance(sl, ast.Tuple) and len(sl.elts) >= 2 \
                and _is_int_literal(sl.elts[1]):
            hits.append((node.lineno, ast.unparse(sl)))
    return hits


# ───────────────────────────── 1+2. 规则双向证伪力（合成用例） ─────────────────────────────

# 合成用例：行号即注释编号。L3/L4/L7 应命中；L5/L6/L8/L9 应豁免。
_SYNTHETIC = '''import pandas as pd
def f(raw, other, matrix, s, n, i, j):
    a = raw.iloc[:, 0]                       # L3  应命中（取上游列位置）
    b = raw.iloc[:, [1, 3]]                  # L4  应命中（列位置列表）
    c = s.str.extract(r"(\\d+)").iloc[:, 0]   # L5  应豁免（extract 返回值）
    d = other.iloc[-1]                       # L6  不应拦（取行）
    e = matrix.iloc[0, 1]                    # L7  应命中（矩阵字面量也是位置取列）
    h = matrix.iloc[i, j]                    # L8  不应拦（Name 下标，静态不可判定）
    g = other.iloc[:n, other.columns.get_loc("k")]   # L9 不应拦（按列名解析）
    return a, b, c, d, e, h, g
'''


def test_scanner_detects_positional_column_access():
    """🔴 承重用例（正向）：合成代码里 3 处位置取列必须全部命中。

    若规则被改成「永不命中」（删 ``_is_int_literal`` / 不看第二元素），本用例红。
    """
    hits = find_positional_column_access(_SYNTHETIC)
    got = sorted(ln for ln, _ in hits)
    assert got == [3, 4, 7], (
        f"扫描器漏检/多检：got={got} want=[3, 4, 7]（明细 {hits}）"
    )
    # 明细也要对：命中的 slice 形态
    slices = {ln: sl for ln, sl in hits}
    assert slices[3] == "(:, 0)"
    assert slices[4] == "(:, [1, 3])"
    assert slices[7] == "(0, 1)"


def test_scanner_has_no_false_positives():
    """🔴 承重用例（反向）：4 处安全形态必须全部豁免。

    若规则被改成「过度拦截」（去掉 extract 豁免 / 不区分行与列），本用例红。
    """
    hits = find_positional_column_access(_SYNTHETIC)
    hit_lines = {ln for ln, _ in hits}
    for safe in (5, 6, 8, 9):
        assert safe not in hit_lines, (
            f"误伤安全形态 L{safe}（extract 返回值/取行/Name 下标/按列名解析）"
        )


# ───────────────────────────── 3. 仓库全扫（真正的回归防线） ─────────────────────────────

def _iter_repo_py_files():
    for d in _SCAN_DIRS:
        base = _ROOT / d
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [x for x in dirnames if x != "__pycache__"]
            for fn in sorted(filenames):
                if fn.endswith(".py"):
                    yield Path(dirpath) / fn
    for fn in sorted(os.listdir(_ROOT)):
        if fn.endswith(".py"):
            yield _ROOT / fn


def test_repo_has_no_positional_column_access():
    """🔴 承重用例（仓库级）：全部生产/测试代码不得出现按位置取列。

    新增 ``iloc[:, N]`` → 本用例红，并列出全部 ``文件:行`` 便于直接定位。
    """
    violations = []
    for p in _iter_repo_py_files():
        try:
            hits = find_positional_column_access(
                p.read_text(encoding="utf-8")
            )
        except (SyntaxError, UnicodeDecodeError):
            continue                      # 语法错误由其它测试/导入失败负责
        for ln, sl in hits:
            rel = p.relative_to(_ROOT).as_posix()
            violations.append(f"{rel}:{ln} iloc[{sl}]")
    assert not violations, (
        f"发现 {len(violations)} 处按位置取列"
        "（铁律 ㉙：取列一律按列名，缺列响亮 raise）：\n  "
        + "\n  ".join(violations)
    )
