"""M5-D 第二批 回归护栏 —— 全仓「按位置 INSERT」防回退守卫（**纯 AST**）。

背景
----
industry_spot / industry_stocks / financial_data / lhb_daily / stock_news 五张表长期 0 行，
根因之一是 ``insert_*`` 用「按位置」写入：

    INSERT INTO <表> SELECT * FROM write_df

只要 write_df 的列数/列序与建表 DDL 不完全一致（上游少列/多列/换名/换序），DuckDB 就抛
BinderException，写入静默失败（被调用方 ``except: pass`` 吞成"没写"）。本守卫在 CI 层拦截
此类回归：任何**生产代码**里的字符串常量，只要匹配
「``INSERT [OR REPLACE|OR IGNORE] INTO <标识符> SELECT *``」（表名后**不含** ``BY NAME``
/ 显式列清单），一律报红。

为什么把 ``OR REPLACE`` / ``OR IGNORE`` 也一并纳入
--------------------------------------------------
本库大量写路径惯用 ``INSERT OR REPLACE INTO <表> ...``（如 ``data/database.py`` 的
daily_kline / signal_records / index_daily）。DuckDB 下 ``INSERT OR REPLACE`` 与裸 ``INSERT``
**同样按位置喂列**，危险相同；若只拦裸 ``INSERT INTO``，则等价的
「``INSERT OR REPLACE INTO <表> SELECT *``」回退路径会**永远漏检**（原始缺口，M11-A 补齐）。
``OR IGNORE`` 同理。注意 ``OR REPLACE ... BY NAME SELECT *`` 仍安全（``BY NAME`` 按名匹配），
继续放行。

为什么 ``INSERT [OR ...] INTO <表> BY NAME SELECT *`` 是安全的
--------------------------------------------------------------
DuckDB 的 ``BY NAME`` 语义是**按列名**映射，``SELECT *`` 在其下与列序无关，属推荐写法
（如 ``tools/build_adj_factor.py``）。故守卫只拦「表名后**直接**跟 ``SELECT *``」的位置式
写法，不误伤 ``BY NAME``。

为什么排除 ``tests/``
--------------------
本守卫自带的证伪力用例会把 ``INSERT INTO t SELECT * FROM write_df`` 作为**源码字符串**
写进临时文件；若守卫连 ``tests/`` 也扫，会把自己的用例误报为违规（自伤）。守卫只针对
**生产代码**（data/ / ui/ / tools/ / 根模块等）。

证伪力
------
* ``test_detects_positional_insert`` —— 裸的位置式 INSERT 必被检出；
* ``test_detects_or_replace_or_ignore_variants`` —— ``INSERT OR REPLACE/OR IGNORE ... SELECT *``
  必被检出；而 ``OR REPLACE ... BY NAME SELECT *`` 仍放行（承重用例，覆盖原始缺口）；
* ``test_detects_multiline_and_fstring`` —— 多行 SQL 常量 / f-string 动态表名都能命中；
* ``test_explicit_columns_and_by_name_are_not_flagged`` —— 判别性：显式列 / BY NAME 均放行；
* ``test_detection_power_is_load_bearing`` —— 把检测正则替换为「永不命中」后同一输入漏检，
  证明命中确实来自该正则（非橡皮图章）。
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

# 「INSERT [OR REPLACE|OR IGNORE] INTO <表> SELECT *」——表名后**仅**允许空白，随即 ``SELECT *``
# （无 ``BY NAME`` / 无显式列清单）。因表名之后必须紧跟 ``SELECT``，``... BY NAME SELECT *`` 天然不匹配（安全）。
_POSITIONAL_INSERT_RE = re.compile(
    r"INSERT(?:\s+OR\s+(?:REPLACE|IGNORE))?\s+INTO\s+([A-Za-z_][A-Za-z0-9_.]*)\s+SELECT\s+\*",
    re.IGNORECASE,
)

# 遍历时跳过的目录（含这些路径段的一律不扫）。
_EXCLUDED_DIR_PARTS = frozenset({
    ".git", "__pycache__", ".venv", "venv", "env",
    "node_modules", "build", "dist",
    ".mypy_cache", ".ruff_cache", ".pytest_cache", ".tox", ".eggs",
})


def _repo_root() -> Path:
    """仓库根目录（本文件位于 <root>/tests/ 之下）。"""
    return Path(__file__).resolve().parent.parent


def _iter_production_py_files(root: Path):
    """产出生产 ``*.py``（排除 ``tests/`` 与被忽略目录）。"""
    for path in sorted(root.rglob("*.py")):
        if set(path.parts) & _EXCLUDED_DIR_PARTS:
            continue
        rel = path.relative_to(root)
        if rel.parts and rel.parts[0] == "tests":
            continue
        yield path


def _string_literals(tree: ast.AST):
    """产出 ``(lineno, text)``：普通 str 常量 + 拼接后的 f-string 文本。

    f-string 内的 ``FormattedValue`` 以占位符 ``x`` 代入，使 ``INSERT INTO {table}
    SELECT * ...`` 这类动态表名也逃不掉（占位符是词字符，可被表名正则匹配）。
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.lineno, node.value
        elif isinstance(node, ast.JoinedStr):
            parts: list[str] = []
            for v in node.values:
                if isinstance(v, ast.Constant) and isinstance(v.value, str):
                    parts.append(v.value)
                else:
                    parts.append("x")      # FormattedValue → 占位
            yield node.lineno, "".join(parts)


def find_positional_inserts(path: Path) -> list[tuple[int, str]]:
    """返回单文件内「按位置 INSERT」命中列表：``(行号, 表名)``（行号为命中所在真实行）。"""
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    hits: list[tuple[int, str]] = []
    for line_no, text in _string_literals(tree):
        for m in _POSITIONAL_INSERT_RE.finditer(text):
            # 多行 SQL 常量：用前置换行数把「字面量起始行」校正到「命中所在行」。
            real_line = line_no + text[: m.start()].count("\n")
            hits.append((real_line, m.group(1)))
    return hits


def collect_repo_positional_inserts() -> dict[str, list[tuple[int, str]]]:
    """扫描全仓生产代码，返回 ``{相对路径: [(行号, 表名), ...]}``（空 dict 表示干净）。"""
    root = _repo_root()
    results: dict[str, list[tuple[int, str]]] = {}
    for path in _iter_production_py_files(root):
        hits = find_positional_inserts(path)
        if hits:
            results[path.relative_to(root).as_posix()] = hits
    return results


# ───────────────────────── 1. 主守卫 ─────────────────────────

def test_no_positional_insert_in_repo():
    """生产代码不得出现「按位置 INSERT ... SELECT * ...」（BY NAME 例外）。"""
    results = collect_repo_positional_inserts()
    detail = "\n".join(
        f"  {rel}: " + ", ".join(f"L{line}({tbl})" for line, tbl in hits)
        for rel, hits in sorted(results.items())
    )
    assert results == {}, (
        "检测到按位置 INSERT（应改为显式列名 INSERT；列序无关的写法请用 BY NAME）：\n"
        + detail
    )


# ───────────────────────── 2. 扫描范围自检 ─────────────────────────

def test_scan_covers_production():
    """守卫范围不得静默为空：必须真的扫到生产目录，且不纳 tests/。"""
    root = _repo_root()
    rel = {p.relative_to(root).as_posix() for p in _iter_production_py_files(root)}
    assert len(rel) >= 50, f"扫到的生产 .py 过少（{len(rel)}），扫描范围疑似被误缩"
    assert any(r.startswith("data/") for r in rel), "未扫到 data/ 生产模块"
    assert any(r.startswith("tools/") for r in rel), "未扫到 tools/ 生产模块"
    assert not any(r.startswith("tests/") for r in rel), "tests/ 不应被生产扫描纳入"


# ───────────────────────── 3. 证伪力（自带） ─────────────────────────

def _write(tmp_path: Path, name: str, body: str) -> Path:
    p = tmp_path / name
    p.write_text(body, encoding="utf-8")
    return p


def test_detects_positional_insert(tmp_path):
    """裸的位置式 INSERT 必须被检出（否则守卫是空操作）。"""
    bad = _write(tmp_path, "bad.py",
                 'conn.execute("INSERT INTO t SELECT * FROM write_df")\n')
    assert find_positional_inserts(bad) == [(1, "t")]


def test_detects_multiline_and_fstring(tmp_path):
    """多行 SQL 常量 / f-string 动态表名都要能命中。"""
    multi = _write(tmp_path, "multi.py",
                   'q = """\nINSERT INTO zt_pool_daily\nSELECT * FROM write_df\n"""\n')
    assert find_positional_inserts(multi) == [(2, "zt_pool_daily")]

    fs = _write(tmp_path, "fs.py",
                'q = f"INSERT INTO {table} SELECT * FROM write_df"\n')
    assert find_positional_inserts(fs) == [(1, "x")]   # 占位表名 x


def test_detects_or_replace_or_ignore_variants(tmp_path):
    """``OR REPLACE`` / ``OR IGNORE`` 等价位置式写法必须被检出（否则是同族漏检）。

    这两条是承重用例：本库惯用 ``INSERT OR REPLACE INTO <表> ...``，一旦去掉 ``BY NAME``
    即退化为按位置插入，而旧正则（仅 ``INSERT\\s+INTO``）对此**永不命中**（M11-A 补齐的缺口）。
    第三条是判别性反例：``OR REPLACE ... BY NAME SELECT *`` 先按名匹配、仍安全，不得误报。
    """
    repl = _write(tmp_path, "or_replace.py",
                  'q = "INSERT OR REPLACE INTO t SELECT * FROM df"\n')
    assert find_positional_inserts(repl) == [(1, "t")]

    ign = _write(tmp_path, "or_ignore.py",
                 'q = "INSERT OR IGNORE INTO t SELECT * FROM df"\n')
    assert find_positional_inserts(ign) == [(1, "t")]

    # 安全形态：``OR REPLACE`` + ``BY NAME`` 按名映射，不得误报。
    safe = _write(tmp_path, "or_replace_byname.py",
                  'q = "INSERT OR REPLACE INTO t BY NAME SELECT * FROM df"\n')
    assert find_positional_inserts(safe) == []


def test_explicit_columns_and_by_name_are_not_flagged(tmp_path):
    """判别性：显式列名 / BY NAME 的位置式 SELECT * 一律放行。"""
    explicit = _write(tmp_path, "explicit.py",
                      'q = "INSERT INTO t (a, b) SELECT a, b FROM write_df"\n')
    assert find_positional_inserts(explicit) == []

    byname = _write(tmp_path, "byname.py",
                    'q = "INSERT INTO t BY NAME SELECT * FROM write_df"\n')
    assert find_positional_inserts(byname) == []


def test_fstring_explicit_columns_not_flagged(tmp_path):
    """f-string + 显式列（真实写法）不得被误报。"""
    ok = _write(tmp_path, "fs_cols.py",
                'q = f"INSERT INTO {table} ({cols}) SELECT {cols} FROM write_df"\n')
    assert find_positional_inserts(ok) == []


def test_detection_power_is_load_bearing(tmp_path):
    """检测逻辑必须承重：把正则替换为「永不命中」等价物后，同一输入应漏检。"""
    bad = _write(tmp_path, "load_bearing.py",
                 'conn.execute("INSERT INTO t SELECT * FROM write_df")\n')
    real = _POSITIONAL_INSERT_RE
    try:
        # 反例：把「匹配」退化为「永不匹配」，证明上面的命中确实来自该正则。
        globals()["_POSITIONAL_INSERT_RE"] = re.compile(r"(?!x)x")
        assert find_positional_inserts(bad) == []
    finally:
        globals()["_POSITIONAL_INSERT_RE"] = real
    assert find_positional_inserts(bad) == [(1, "t")]


if __name__ == "__main__":       # pragma: no cover - 手动自检入口
    res = collect_repo_positional_inserts()
    print(res or "<clean>")
