# -*- coding: utf-8 -*-
"""run 收尾哨兵守卫。

🔴 为什么必须钉住
2026-10-16 的 run 崩在 akshare 第 1612 只，日志止于 traceback —— 既无 [FAILED] 也无
[exit code]，于是「今天到底跑完没有」这件事**没有任何东西在检查**，静默了 11 天。
本工具的判据只有一条：最近一次 run 段末尾必须有 [exit code]。

🔴 证伪力：把"取最后一次 run"改成第一次 → test_uses_last_run 红；
           把"没找到 exit code"当成收尾 → test_unfinished_run 红。
"""
from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import tools.check_sync_run as csr  # noqa: E402


def _ok_run(day="2026/10/27", code=0):
    return [f"======= start {day} 18:00:01.77 =======",
            "[preflight] OK: 数据库可写打开",
            "[tdx_freshness] OK: 末根 sh000001.day=2026-10-27",
            "导入完成: 5217 行 (5217 只股票)",
            "[OK] all sync steps finished",
            f"[exit code] {code}"]


def _crashed_run(day="2026/10/16"):
    """复刻 10-16：止于 traceback，无 [FAILED]、无 [exit code]。"""
    return [f"======= start {day} 18:42:43.55 =======",
            "导入完成: 0 行 (0 只股票)",
            "[1612/5237] 300126  +1Fatal Python error: PyEval_SaveThread",
            "Thread 0x000019ac (most recent call first):",
            'File "...\\ssl.py", line 1103 in read']


# ─────────────────────────── analyze ───────────────────────────

def test_finished_ok():
    info = csr.analyze(_ok_run())
    assert info["found"] and info["finished"] and info["exit_code"] == 0


def test_unfinished_run():
    """核心用例：崩在 traceback → 必须判「未收尾」。"""
    info = csr.analyze(_crashed_run())
    assert info["found"] and not info["finished"] and info["exit_code"] is None
    assert any("Fatal Python error" in ln for ln in info["tail"]), info["tail"]


def test_nonzero_exit_with_failed_step():
    lines = _ok_run(code=1)
    lines.insert(-1, "[FAILED] sync step (0.5) db_integrity failed (exit code 4)")
    info = csr.analyze(lines)
    assert info["finished"] and info["exit_code"] == 1
    assert "db_integrity" in (info["failed_step"] or "")


def test_uses_last_run():
    """一天多次 run（手动补跑）时，要看**最后**那次。"""
    lines = _ok_run("2026/10/26") + _crashed_run("2026/10/27")
    info = csr.analyze(lines)
    assert "2026/10/27" in info["start"]
    assert not info["finished"], "取了第一次 run → 会误判为已收尾"


def test_mixed_log_ignores_earlier_unfinished():
    """上次没收尾、这次收尾了 → 判定以最近一次为准。"""
    lines = _crashed_run("2026/10/16") + _ok_run("2026/10/17")
    info = csr.analyze(lines)
    assert info["finished"] and info["exit_code"] == 0
    assert "2026/10/17" in info["start"]


def test_crlf_and_blank_lines_tolerated():
    raw = "\r\n".join(_ok_run()) + "\r\n\r\n"
    info = csr.analyze(raw.split("\n"))
    assert info["finished"] and info["exit_code"] == 0


def test_no_run_found():
    info = csr.analyze(["nothing here", "just noise"])
    assert info == {"found": False}


# ─────────────────────────── CLI ───────────────────────────

def _write(tmp_path, lines):
    p = tmp_path / "log.txt"
    p.write_text("\n".join(lines), encoding="utf-8")
    return p


def test_main_ok(tmp_path, capsys):
    rc = csr.main(["--log", str(_write(tmp_path, _ok_run()))])
    assert rc == csr.EXIT_OK
    assert "正常收尾" in capsys.readouterr().out


def test_main_unfinished(tmp_path, capsys):
    rc = csr.main(["--log", str(_write(tmp_path, _crashed_run()))])
    assert rc == csr.EXIT_UNFINISHED
    out = capsys.readouterr().out
    assert "NOT FINISHED" in out and "Fatal Python error" in out


def test_main_nonzero(tmp_path):
    rc = csr.main(["--log", str(_write(tmp_path, _ok_run(code=1)))])
    assert rc == csr.EXIT_NONZERO


def test_main_missing_log(tmp_path):
    assert csr.main(["--log", str(tmp_path / "nope.log")]) == csr.EXIT_NO_LOG


if __name__ == "__main__":       # pragma: no cover
    import subprocess
    raise SystemExit(subprocess.call([sys.executable, "-m", "pytest", __file__, "-q"]))
