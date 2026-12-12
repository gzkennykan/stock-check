"""`tools/sync_guard.py` 守卫：判据必须是「**最后一次** run 有 [exit code]」。

🔴 证伪力：
* 若有人把 `run_completed` 改成「整份日志里出现过 [exit code]」（而不是最后一段），
  `test_last_run_crashed_is_not_completed` 立刻变红 —— 这正是 2026-12-04 的形状：
  前面几次 run 都正常收尾，最后一次崩溃没写完，判据一松就会把崩溃当成成功。
* 若有人忽略 exit code 的值（只看有没有），`test_exit_code_nonzero` 变红。

## 2026-12-12 新增：三条预算铁律的守卫
* `test_attempt_timeout_covers_worst_case_chain` —— 单次超时必须 ≥ 链上各步有界等待之和，
  否则看护自己会把一条正常的长链掐死（旧值 3600s 就是这样）。
* `test_task_xml_limit_covers_guard_budget` —— 计划任务 `ExecutionTimeLimit` 必须 ≥ 看护
  总预算，否则调度器会在重试发生前硬杀整棵进程树（**这正是缺陷 A**）。
* `test_timeout_does_not_retry` / `test_timeout_kills_whole_tree` —— 超时不得重试，
  且必须杀整棵进程树（只杀直接子进程会留下独占 DuckDB 的孤儿）。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tools.sync_guard import (
    DEFAULT_ATTEMPT_TIMEOUT,
    DEFAULT_TOTAL_BUDGET,
    EXIT_NOT_FINISHED,
    EXIT_TIMEOUT,
    budget_allows,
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

_TASK_XML = _ROOT / "StockSystemDailySync.xml"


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
        return 1, False               # cmd 返回 1，但日志未收尾

    monkeypatch.setattr(g, "_run_bat", fake_run_bat)
    monkeypatch.setattr(g, "_log_size", lambda: 0)
    monkeypatch.setattr(g, "_read_from", lambda off: _CRASH)

    rc = g.main(["--max-retries", "1"])
    assert rc == EXIT_NOT_FINISHED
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
        return 0, False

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
        return 1, False

    bad = _HEAD + "[FAILED] sync step (0.5) db_integrity failed\n[exit code] 1\n"
    monkeypatch.setattr(g, "_run_bat", fake_run_bat)
    monkeypatch.setattr(g, "_log_size", lambda: 0)
    monkeypatch.setattr(g, "_read_from", lambda off: bad)

    assert g.main(["--max-retries", "2"]) == 1
    assert calls["run"] == 1


# ─────────────── 预算铁律（2026-12-12 缺陷 A） ───────────────

def _iso_duration_seconds(text: str) -> float:
    """解析 `PT5H` / `PT1H30M` 这类 ISO-8601 时长为秒。"""
    m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", text.strip())
    assert m, f"无法解析时长: {text!r}"
    h, mi, s = (int(g or 0) for g in m.groups())
    return h * 3600 + mi * 60 + s


def test_attempt_timeout_covers_worst_case_chain():
    """单次 bat 超时必须 ≥ 链上「有界等待」之和 + 常规作业余量。

    🔴 证伪点：把 `DEFAULT_ATTEMPT_TIMEOUT` 改回 3600 → 本条立即变红。
    链上两个有界等待各 1800s（preflight_db / check_tdx_freshness），加上常规作业
    与 akshare 补缺，3600s 会在「等锁 + 等下载」的那天把一条正常长链掐死。
    """
    preflight_wait = 1800      # tools/preflight_db.py --wait-seconds 默认
    tdx_wait = 1800            # tools/check_tdx_freshness.py --wait-seconds 默认
    # 常规作业实测约 190s；akshare 补缺最坏约 3200s。此处只取保守下界做守卫：
    # 两个有界等待之和 + 30 分钟作业余量。
    required = preflight_wait + tdx_wait + 1800
    assert DEFAULT_ATTEMPT_TIMEOUT >= required, (
        f"单次超时 {DEFAULT_ATTEMPT_TIMEOUT:.0f}s < 链最坏耗时下界 {required:.0f}s；"
        "看护会把自己掐死一条正常的长链")


def test_task_xml_limit_covers_guard_budget():
    """🔴 缺陷 A 本体：计划任务时限必须 ≥ 看护总预算。

    证伪点：把 `StockSystemDailySync.xml` 的 `ExecutionTimeLimit` 改回 `PT1H`
    （3600s）→ 本条立即变红。因为时限从**任务启动**计时且 `AllowHardTerminate=true`，
    到点会硬杀整棵 guard 进程树，重试永远不会发生 —— 正是看护要解决的症状，
    只是凶手换成了调度器自己。
    """
    text = _TASK_XML.read_bytes().decode("utf-16")
    m = re.search(r"<ExecutionTimeLimit>([^<]+)</ExecutionTimeLimit>", text)
    assert m, "任务 XML 里找不到 ExecutionTimeLimit"
    limit = _iso_duration_seconds(m.group(1))
    assert limit >= DEFAULT_TOTAL_BUDGET, (
        f"任务时限 {m.group(1)}（{limit:.0f}s）< 看护总预算 "
        f"{DEFAULT_TOTAL_BUDGET:.0f}s ⇒ 调度器会在重试发生前硬杀看护进程树")


def test_task_xml_allows_hard_terminate_is_understood():
    """确认 `AllowHardTerminate` 仍为 true —— 它是上面那条守卫成立的前提。

    若有人把它改成 false，时限到点不会硬杀，本模块的「调度器会杀看护」论证失效，
    需要重新评估（届时这条会红，提醒复核）。
    """
    text = _TASK_XML.read_bytes().decode("utf-16")
    assert "<AllowHardTerminate>true</AllowHardTerminate>" in text


def test_budget_allows_requires_full_attempt():
    """预算判据是「够跑满一次」，不是「还有剩余」。"""
    ok, _ = budget_allows(0.0, 7200.0, 14400.0)
    assert ok is True
    # 剩余 7200 恰好等于单次上限 → 允许（边界含等号）
    ok, _ = budget_allows(7200.0, 7200.0, 14400.0)
    assert ok is True
    # 只剩 7199s → 不够跑满一次，必须拒绝
    ok, why = budget_allows(7201.0, 7200.0, 14400.0)
    assert ok is False
    assert "不够完整再跑一次" in why


def test_main_refuses_retry_when_budget_exhausted(monkeypatch, capsys):
    """第一次崩溃后剩余预算不够再跑一次 → 不重试，rc=9，且必须说明原因。"""
    from tools import sync_guard as g

    calls = {"run": 0}

    def fake_run_bat(extra, timeout):
        calls["run"] += 1
        return 1, False

    monkeypatch.setattr(g, "_run_bat", fake_run_bat)
    monkeypatch.setattr(g, "_log_size", lambda: 0)
    monkeypatch.setattr(g, "_read_from", lambda off: _CRASH)

    # 🔴 判据必须与「桩跑了多久」无关：预算检查用的是**真实耗时**，而桩是瞬时的，
    #    所以不能靠"第一次跑完把预算烧光"来触发（那依赖真实耗时，测试不稳定）。
    #    改为让总预算本身就小于单次上限 ⇒ 无论已耗时多少，剩余都必然不够。
    rc = g.main(["--max-retries", "1", "--timeout", "7200",
                 "--total-budget", "100"])
    assert rc == EXIT_NOT_FINISHED
    assert calls["run"] == 1, "预算不足时不得再跑第二次"
    out = capsys.readouterr().out
    assert "预算不足，放弃重试" in out


def test_timeout_does_not_retry(monkeypatch, capsys):
    """🔴 超时不是崩溃：超时后**不得重试**，返回 rc=8。

    证伪点：把 `_run_bat` 的 timed_out 分支改成继续循环 → 本条变红。
    超时意味着外部条件（等锁 / 等通达信下载）未满足，重跑只会把同样的等待再做一遍。
    """
    from tools import sync_guard as g

    calls = {"run": 0}

    def fake_run_bat(extra, timeout):
        calls["run"] += 1
        return -1, True              # 超时，且日志未收尾

    monkeypatch.setattr(g, "_run_bat", fake_run_bat)
    monkeypatch.setattr(g, "_log_size", lambda: 0)
    monkeypatch.setattr(g, "_read_from", lambda off: _CRASH)

    rc = g.main(["--max-retries", "1"])
    assert rc == EXIT_TIMEOUT
    assert calls["run"] == 1, "超时后不得重试"
    out = capsys.readouterr().out
    assert "不重试，需人工介入" in out


def test_timeout_kills_whole_tree(monkeypatch, capsys):
    """🔴 超时必须杀**整棵**进程树，不能只杀直接子进程。

    证伪点：把 `kill_tree` 换成 `proc.kill()` 或删掉 `/T` → 本条变红。
    只杀 cmd.exe 会留下继续独占 DuckDB 的 python 孤儿，重试的 preflight
    必然再等满 1800s 再失败。
    """
    from tools import sync_guard as g

    killed = {}

    def fake_kill_tree(pid):
        killed["pid"] = pid

    monkeypatch.setattr(g, "kill_tree", fake_kill_tree)

    class _FakeProc:
        pid = 4321

        def __init__(self):
            self._waits = 0

        def wait(self, timeout=None):
            self._waits += 1
            if self._waits == 1:
                import subprocess as sp
                raise sp.TimeoutExpired(cmd="bat", timeout=timeout)
            return -1

    monkeypatch.setattr(g.subprocess, "Popen", lambda cmd, cwd=None: _FakeProc())

    _rc, timed_out = g._run_bat([], 1.0)
    assert timed_out is True
    assert killed.get("pid") == 4321, "超时必须调用 kill_tree 杀整棵进程树"
    out = capsys.readouterr().out
    assert "杀整棵进程树" in out


def test_kill_tree_uses_taskkill_with_tree_flag(monkeypatch):
    """`kill_tree` 必须真的带 `/T`（连子孙）与 `/F`（强制）。"""
    from tools import sync_guard as g

    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return type("R", (), {"returncode": 0})()

    monkeypatch.setattr(g.subprocess, "run", fake_run)
    g.kill_tree(1234)
    cmd = seen["cmd"]
    assert cmd[0].lower().endswith("taskkill.exe") or cmd[0].lower() == "taskkill"
    assert "/T" in cmd and "/F" in cmd
    assert "1234" in cmd


def test_timeout_but_completed_counts_as_success(monkeypatch):
    """超时判定与收尾同时发生时（刚好写完 [exit code]）→ 必须算成功，不能误判成 rc=8。"""
    from tools import sync_guard as g

    def fake_run_bat(extra, timeout):
        return -1, True

    monkeypatch.setattr(g, "_run_bat", fake_run_bat)
    monkeypatch.setattr(g, "_log_size", lambda: 0)
    monkeypatch.setattr(g, "_read_from", lambda off: _OK)

    assert g.main(["--max-retries", "1"]) == 0
