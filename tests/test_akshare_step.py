# -*- coding: utf-8 -*-
"""akshare 段降级包装器的守卫。

为什么要钉住
------------
这个包装器的全部意义是「**只在该容忍的时候容忍**」：
* 当日行情已完整（TDX 导全了）→ 容忍 akshare 崩溃，别拖死整条链（2026-10-16 的教训）；
* 当日行情残缺 → 必须失败，否则 (3)(3.5)(5) 会在半天数据上继续跑，产出错信号。

🔴 证伪力：把 judge_tolerance 改成恒 True → test_rejects_partial_day 红；
           把 main 的「无法判定」分支改成返回 0 → test_fails_when_coverage_unreadable 红。
"""
from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import tools.run_akshare_step as step  # noqa: E402


# ─────────────────────────── 纯函数 ───────────────────────────

def test_tolerates_full_day():
    ok, why = step.judge_tolerance(5217, 5216)
    assert ok, why


def test_rejects_partial_day():
    """崩在第 1612 只 → 当日只有 1203 行之类，必须判不完整。"""
    ok, why = step.judge_tolerance(1203, 5217)
    assert not ok and "不完整" not in why  # why 里给的是百分比
    assert "23.06%" in why, why


def test_rejects_empty_day():
    ok, _ = step.judge_tolerance(0, 5217)
    assert not ok


def test_rejects_when_no_baseline():
    ok, why = step.judge_tolerance(5217, 0)
    assert not ok and "无法判定" in why


def test_threshold_boundary():
    """95% 是包含边界：恰好在阈值上要容忍，差一点点要拒。"""
    assert step.judge_tolerance(950, 1000)[0] is True
    assert step.judge_tolerance(949, 1000)[0] is False


def test_custom_threshold():
    assert step.judge_tolerance(960, 1000, threshold=0.99)[0] is False


# ─────────────────────────── 主流程 ───────────────────────────

def _patch(monkeypatch, rc, rows):
    monkeypatch.setattr(step, "run_child", lambda argv=None: rc)
    if isinstance(rows, Exception):
        def _boom(db):
            raise rows
        monkeypatch.setattr(step, "_coverage", _boom)
    else:
        monkeypatch.setattr(step, "_coverage", lambda db: rows)


def test_ok_when_child_succeeds(monkeypatch, capsys):
    _patch(monkeypatch, 0, (5217, 5217))
    assert step.main([]) == step.EXIT_OK
    assert "OK" in capsys.readouterr().out


def test_tolerates_crash_when_day_complete(monkeypatch, capsys):
    """核心用例：子进程硬崩，但当日行情完整 → 返回 0，链继续。"""
    _patch(monkeypatch, 3221225786, (5217, 5216))
    assert step.main([]) == step.EXIT_OK
    out = capsys.readouterr().out
    assert "WARN" in out and "容忍" in out


def test_fails_when_day_incomplete(monkeypatch, capsys):
    _patch(monkeypatch, 3221225786, (1203, 5217))
    assert step.main([]) == step.EXIT_INCOMPLETE
    assert "FAIL" in capsys.readouterr().out


def test_fails_when_coverage_unreadable(monkeypatch, capsys):
    """读不了库就无法证明当日完整 → 宁可不放行。"""
    _patch(monkeypatch, 3221225786, RuntimeError("db locked"))
    assert step.main([]) == step.EXIT_INCOMPLETE
    assert "无法读取库" in capsys.readouterr().out


if __name__ == "__main__":       # pragma: no cover
    import subprocess
    raise SystemExit(subprocess.call([sys.executable, "-m", "pytest", __file__, "-q"]))
