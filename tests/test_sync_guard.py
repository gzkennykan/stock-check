"""`tools/sync_guard.py` 守卫：判据必须是「**最后一次** run 有 [exit code]」。

🔴 证伪力：
* 若有人把 `run_completed` 改成「整份日志里出现过 [exit code]」（而不是最后一段），
  `test_last_run_crashed_is_not_completed` 立刻变红 —— 这正是 2026-12-04 的形状：
  前面几次 run 都正常收尾，最后一次崩溃没写完，判据一松就会把崩溃当成成功。
* 若有人忽略 exit code 的值（只看有没有），`test_exit_code_nonzero` 变红。
"""
from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tools.sync_guard import (
    last_run,
    run_completed,
    run_exit_code,
    split_runs,
)

_HEAD = "======= start 2026/12/03 18:00:01.69 =======\n"
_OK = _HEAD + "[preflight] OK\n[OK] all sync steps finished\n[exit code] 0\n"
_HEAD2 = "======= start 2026/12/04 18:00:02.03 =======\n"
_CRASH = _HEAD2 + ("[preflight] OK\nFatal Python error: PyEval_SaveThread ...\n"
                   "Thread 0x00000fb0 (most recent call first):\n")


def test_split_runs():
    text = "前言\n" + _OK + _CRASH
    runs = split_runs(text)
    assert len(runs) == 2
    assert "[exit code] 0" in runs[0]
    assert "Fatal Python error" in runs[1]


def test_no_run():
    assert split_runs("没有 start 标记") == []
    assert last_run("没有 start 标记") == ""
    assert run_completed("没有 start 标记") is False
    assert run_exit_code("没有 start 标记") is None


def test_completed_run():
    assert run_completed(_OK) is True
    assert run_exit_code(_OK) == 0


def test_exit_code_nonzero():
    text = _HEAD + "[FAILED] sync step (0.5) db_integrity failed (exit code 4)\n[exit code] 1\n"
    assert run_completed(text) is True
    assert run_exit_code(text) == 1          # 收尾了，但失败


def test_last_run_crashed_is_not_completed():
    """🔴 2026-12-04 的真实形状：前面成功、最后一段崩溃未收尾 → 必须判 False。"""
    text = _OK + _CRASH
    assert run_completed(text) is False
    assert run_exit_code(text) is None


def test_main_retries_when_crash(monkeypatch, capsys):
    """未收尾 → 必须重试到上限，并以 rc=9 退出（全打桩，不碰真实日志）。"""
    from tools import sync_guard as g

    calls = {"run": 0}

    def fake_run_bat(extra, timeout):
        calls["run"] += 1
        return 1                       # cmd 返回 1，但日志未收尾

    monkeypatch.setattr(g, "_run_bat", fake_run_bat)
    monkeypatch.setattr(g, "_log_size", lambda: 0)
    monkeypatch.setattr(g, "_read_from", lambda off: _CRASH)

    rc = g.main(["--max-retries", "1"])
    assert rc == 9
    assert calls["run"] == 2, "默认重试 1 次 ⇒ 共跑 2 次"
    out = capsys.readouterr().out
    assert "第 1 次重试" in out
    assert "FATAL: 连续 2 次未收尾" in out


def test_main_success_no_retry(monkeypatch):
    """一次就收尾 → 只跑 1 次，rc=0。"""
    from tools import sync_guard as g

    calls = {"run": 0}

    def fake_run_bat(extra, timeout):
        calls["run"] += 1
        return 0

    monkeypatch.setattr(g, "_run_bat", fake_run_bat)
    monkeypatch.setattr(g, "_log_size", lambda: 0)
    monkeypatch.setattr(g, "_read_from", lambda off: _OK)

    assert g.main(["--max-retries", "2"]) == 0
    assert calls["run"] == 1


def test_main_returns_1_on_nonzero_exit(monkeypatch):
    """收尾但 exit=1 → 不再重试，返回 1（重试只在"没跑完"时发生）。"""
    from tools import sync_guard as g

    calls = {"run": 0}

    def fake_run_bat(extra, timeout):
        calls["run"] += 1
        return 1

    bad = _HEAD + "[FAILED] sync step (0.5) db_integrity failed\n[exit code] 1\n"
    monkeypatch.setattr(g, "_run_bat", fake_run_bat)
    monkeypatch.setattr(g, "_log_size", lambda: 0)
    monkeypatch.setattr(g, "_read_from", lambda off: bad)

    assert g.main(["--max-retries", "2"]) == 1
    assert calls["run"] == 1
