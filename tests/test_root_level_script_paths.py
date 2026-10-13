"""守卫：仓库**根一级**脚本的路径算术不得多爬一层（`X.parent.parent`）。

背景（实测缺陷，2026-10-13 修复 `scheduler.py`）
------------------------------------------------
``scheduler.py`` 位于**仓库根**，却写成 ``Path(__file__).parent.parent / "data_cache"``
⇒ ``.parent`` = 仓库根、``.parent.parent`` = **``D:\\``** ⇒ ``_CONFIG_DIR`` =
**``D:\\data_cache``**（**仓库外**）。触发点是 ``app.py:371 render_settings()`` →
``ui/sidebar.py`` 的 ``get_config()`` → ``scheduler._load_config()`` 里**无条件**的
``mkdir(parents=True, exist_ok=True)`` ⇒ **每次启动应用**都在 ``D:\\`` 造一次目录；
一旦保存推送设置，企微/钉钉 Webhook 密钥就会被写到仓库外。

为什么只有「根一级」文件会错
----------------------------
``data/*.py`` / ``tools/*.py`` / ``tests/*.py`` / ``backtest/*.py`` 都**深一层**，
对它们 ``.parent.parent`` **恰好**是仓库根（正确）；只有根一级文件才该写 ``.parent``。
实测：修前 7 个 ``data/*.py`` 的缓存目录 7/7 全部正确，根一级只有 ``scheduler.py`` 出错。

两条守卫
--------
1. 形态级 ``test_root_level_files_do_not_climb_two_levels``：
   根一级 ``*.py`` 的 **AST** 里不得出现 ``X.parent.parent``。
   用 AST 而非文本扫描 —— 本文件的注释与 ``scheduler.py`` 的注释里都写着这个字面量，
   文本扫描会自伤（假红）。
   证伪力：把 ``scheduler.py`` 改回 ``.parent.parent`` → 立刻红。
2. 语义级 ``test_scheduler_config_dir_is_inside_repo``：
   ``scheduler._CONFIG_DIR`` 必须等于 ``config.ROOT_DIR / "data_cache"``（即 ``config.DATA_DIR``），
   且**落在仓库内**。证伪力：同上。
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def _parent_parent_hits(source: str) -> list[int]:
    """返回源码 AST 中 ``X.parent.parent`` 所在行号（注释/字符串不参与）。"""
    tree = ast.parse(source)
    hits: list[int] = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Attribute) and node.attr == "parent"
                and isinstance(node.value, ast.Attribute)
                and node.value.attr == "parent"):
            hits.append(node.lineno)
    return sorted(set(hits))


def test_root_level_files_do_not_climb_two_levels():
    """仓库根一级 ``*.py`` 不得出现 ``X.parent.parent``（会多爬一层到盘符根）。"""
    offenders = []
    for p in sorted(_ROOT.glob("*.py")):
        hits = _parent_parent_hits(p.read_text(encoding="utf-8", errors="replace"))
        offenders.extend(f"{p.name}:{ln}" for ln in hits)
    assert not offenders, (
        "仓库根一级脚本不得用 `X.parent.parent`（会多爬一层到盘符根，把产物写到仓库外）；"
        f"根级文件应改写 `.parent` 或直接复用 config 的权威常量。命中：{offenders}"
    )


def test_scheduler_config_dir_is_inside_repo():
    """``scheduler._CONFIG_DIR`` 必须是 ``config.ROOT_DIR / "data_cache"`` 且落在仓库内。"""
    import config
    import scheduler

    cfg_dir = Path(scheduler._CONFIG_DIR).resolve()
    root = Path(config.ROOT_DIR).resolve()
    expected = (root / "data_cache").resolve()

    assert cfg_dir == expected, (
        f"scheduler._CONFIG_DIR 应为 {expected}，实得 {cfg_dir}"
        "（历史上曾因 .parent.parent 漂到仓库外的 D:\\data_cache）"
    )
    assert root in cfg_dir.parents, f"scheduler._CONFIG_DIR {cfg_dir} 落在仓库外！"
    assert cfg_dir == Path(config.DATA_DIR).resolve(), (
        "scheduler 的配置目录必须复用 config.DATA_DIR（单一事实来源），不得手写路径算术"
    )
    assert scheduler._CONFIG_FILE.parent == scheduler._CONFIG_DIR
