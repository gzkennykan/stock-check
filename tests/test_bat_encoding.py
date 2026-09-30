# -*- coding: utf-8 -*-
"""M7 回归护栏 —— 全仓 ``*.bat``/``*.cmd`` 编码与换行守卫（**纯 stdlib**）。

背景（为什么会有这个守卫）
--------------------------
每日链路里有 3 个 ``.bat`` 曾经/可能踩坑：

1. `tools/clean_tdx_minline.bat` 是 **UTF-8 + 纯 LF**，却内含 ``chcp 936`` ——
   cmd.exe 按**控制台代码页**解释 ``.bat``，UTF-8 中文在 936 控制台下必然乱码。
2. `sync_daily.bat` 一旦被误存成 UTF-8，GBK 前导字节会**吞掉换行**，把行尾当成
   另一条命令执行 —— 脚本静默走偏。
3. 纯 LF 的 ``.bat`` 在部分 cmd 构造（label/goto）下行为不稳。

本守卫在 CI 层把这三点钉死：仓库内所有 ``.bat``/``.cmd`` 必须满足
**GBK 可解码 + CRLF 换行 + 无 BOM**。

判定口径（关键）
---------------
* **纯 ASCII** 的文件在 UTF-8 / GBK 下字节完全一致，天然通过（这正是
  「对纯 ASCII 的 UTF-8 正确判定」：不因其自称 UTF-8 而误杀）；
* 只要含**非 ASCII 字节**，就必须能按 **GBK** 解码 —— 否则几乎必然是 UTF-8 中文，
  报红；
* 换行必须是 CRLF（``bare LF == 0``），且开头不得有 UTF-8 BOM。

证伪力
------
* ``test_detects_utf8_chinese_bat`` —— UTF-8 中文 ``.bat`` 必被检出；
* ``test_detects_lf_only_bat`` —— 纯 LF ``.bat`` 必被检出；
* ``test_detects_utf8_bom`` —— 带 BOM 必被检出；
* ``test_pure_ascii_crlf_is_ok`` / ``test_gbk_crlf_is_ok`` —— 判别性：合法文件放行；
* ``test_detection_power_is_load_bearing`` —— 把编码检测替换成「永不报警」后，
  同一 UTF-8 中文输入漏检，证明命中确实来自该检测（非橡皮图章）。
"""
from __future__ import annotations

from pathlib import Path

# 遍历时跳过的目录（路径中含这些段的一律不扫）。
_EXCLUDED_DIR_PARTS = frozenset({
    ".git", "__pycache__", ".venv", "venv", "env",
    "node_modules", "build", "dist",
    ".mypy_cache", ".ruff_cache", ".pytest_cache", ".tox", ".eggs",
})

_GLOB_PATTERNS = ("*.bat", "*.cmd")
_UTF8_BOM = b"\xef\xbb\xbf"


def _repo_root() -> Path:
    """仓库根目录（本文件位于 <root>/tests/ 之下）。"""
    return Path(__file__).resolve().parent.parent


def _iter_bat_files(root: Path):
    """产出仓库内所有 ``*.bat`` / ``*.cmd``（排除被忽略目录），按路径排序。"""
    seen: set[Path] = set()
    out: list[Path] = []
    for pattern in _GLOB_PATTERNS:
        for path in root.rglob(pattern):
            if path in seen:
                continue
            if set(path.parts) & _EXCLUDED_DIR_PARTS:
                continue
            seen.add(path)
            out.append(path)
    return sorted(out)


def _encoding_problem(data: bytes) -> str | None:
    """编码检查：有 BOM → 报错；含非 ASCII 但无法按 GBK 解码 → 报错。"""
    if not data:
        return None
    if data.startswith(_UTF8_BOM):
        return "文件带 UTF-8 BOM（.bat/.cmd 不应有 BOM）"
    try:
        data.decode("gbk")
    except UnicodeDecodeError as exc:
        return f"无法按 GBK 解码（疑似存成了 UTF-8）：{exc}"
    return None


def _eol_problem(data: bytes) -> str | None:
    """换行检查：每一个 ``\\n`` 都必须是 ``\\r\\n`` 的一部分（bare LF == 0）。"""
    n_lf = data.count(b"\n")
    n_crlf = data.count(b"\r\n")
    if n_lf != n_crlf:
        return f"存在裸 LF（LF={n_lf}, CRLF={n_crlf}）—— .bat/.cmd 必须 CRLF"
    return None


def check_bat_bytes(data: bytes) -> list[str]:
    """对单个 ``.bat``/``.cmd`` 的原始字节做全部检查，返回问题清单（空列表=合规）。"""
    problems: list[str] = []
    eol = _eol_problem(data)
    if eol:
        problems.append(eol)
    enc = _encoding_problem(data)
    if enc:
        problems.append(enc)
    return problems


def collect_repo_bat_violations() -> dict[str, list[str]]:
    """扫描全仓 ``.bat``/``.cmd``，返回 ``{相对路径: [问题, ...]}``（空 dict 表示干净）。"""
    root = _repo_root()
    results: dict[str, list[str]] = {}
    for path in _iter_bat_files(root):
        problems = check_bat_bytes(path.read_bytes())
        if problems:
            results[path.relative_to(root).as_posix()] = problems
    return results


# ───────────────────────── 1. 主守卫 ─────────────────────────

def test_all_bat_files_are_gbk_crlf_no_bom():
    """全仓 .bat/.cmd 必须 GBK 可解码 + CRLF + 无 BOM。"""
    violations = collect_repo_bat_violations()
    detail = "\n".join(
        f"  {rel}: " + "; ".join(probs) for rel, probs in sorted(violations.items())
    )
    assert violations == {}, (
        "以下 .bat/.cmd 编码/换行不合规（必须 GBK + CRLF + 无 BOM）：\n" + detail
    )


# ───────────────────────── 2. 扫描范围自检 ─────────────────────────

def test_scan_covers_known_bat_files():
    """守卫范围不得静默为空：至少要扫到已知的链路脚本。"""
    root = _repo_root()
    names = {p.name for p in _iter_bat_files(root)}
    assert len(names) >= 3, f"扫到的 .bat/.cmd 过少（{len(names)}），范围疑似被误缩"
    assert "sync_daily.bat" in names, "未扫到 sync_daily.bat"
    assert "clean_tdx_minline.bat" in names, "未扫到 tools/clean_tdx_minline.bat"


# ───────────────────────── 3. 证伪力（自带） ─────────────────────────

def _write_bytes(tmp_path: Path, name: str, data: bytes) -> Path:
    p = tmp_path / name
    p.write_bytes(data)
    return p


def test_detects_utf8_chinese_bat(tmp_path):
    """UTF-8 中文 .bat（CRLF、无 BOM）必须因「非 GBK」被检出。"""
    bad = _write_bytes(tmp_path, "utf8.bat",
                       "@echo off\r\necho 中文注释\r\n".encode("utf-8"))
    probs = check_bat_bytes(bad.read_bytes())
    assert any("GBK" in p for p in probs), probs


def test_detects_lf_only_bat(tmp_path):
    """纯 LF 的 .bat（哪怕纯 ASCII）必须因「裸 LF」被检出。"""
    bad = _write_bytes(tmp_path, "lf.bat", b"@echo off\necho hi\n")
    probs = check_bat_bytes(bad.read_bytes())
    assert any("LF" in p for p in probs), probs


def test_detects_utf8_bom(tmp_path):
    """带 UTF-8 BOM 的 .bat 必须被检出。"""
    bad = _write_bytes(tmp_path, "bom.bat", _UTF8_BOM + b"@echo off\r\n")
    probs = check_bat_bytes(bad.read_bytes())
    assert any("BOM" in p for p in probs), probs


def test_pure_ascii_crlf_is_ok(tmp_path):
    """判别性：纯 ASCII + CRLF + 无 BOM 的文件必须放行（对纯 ASCII 的正确判定）。"""
    ok = _write_bytes(tmp_path, "ascii.bat", b"@echo off\r\necho hi\r\n")
    assert check_bat_bytes(ok.read_bytes()) == []


def test_gbk_crlf_is_ok(tmp_path):
    """判别性：真正的 GBK 中文 + CRLF 的文件必须放行（不误杀）。"""
    ok = _write_bytes(tmp_path, "gbk.bat", "@echo off\r\necho 中文\r\n".encode("gbk"))
    assert check_bat_bytes(ok.read_bytes()) == []


def test_detection_power_is_load_bearing(tmp_path):
    """检测逻辑必须承重：阉掉编码检测后，同一 UTF-8 中文输入应漏检。"""
    bad = _write_bytes(tmp_path, "load_bearing.bat",
                       "@echo off\r\necho 中文注释\r\n".encode("utf-8"))
    assert check_bat_bytes(bad.read_bytes()) != []      # 正常应报警
    real = _encoding_problem
    try:
        globals()["_encoding_problem"] = lambda data: None   # 等价于「永不报警」
        assert check_bat_bytes(bad.read_bytes()) == []        # 证明命中确来自该检测
    finally:
        globals()["_encoding_problem"] = real
    assert check_bat_bytes(bad.read_bytes()) != []      # 还原后恢复报警


if __name__ == "__main__":       # pragma: no cover - 手动自检入口
    print(collect_repo_bat_violations() or "<clean>")
