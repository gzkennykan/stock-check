"""全库重建前复权的一键流水线（顺序不可颠倒）。

背景
----
自 2026-09-19 起 `daily_kline` 物化的就是**前复权价**（由 `adjust_factor` +
`xdxr_event` 算出）。任何"直接写入原始价"的路径都会把整库复权数据静默报废。

唯一正确的全库重灌链是固定顺序的三步：

    ① tools/rebuild_kline_from_tdx.py   从 .day 重灌**原始价**（按市场过滤丢指数）
    ② tools/build_adj_factor.py         重算后复权累积因子 adjust_factor
    ③ tools/materialize_qfq.py          物化为**前复权价**覆盖 daily_kline

本模块把这三步封装成一次调用，用 subprocess 顺序执行、流式回显、**任一步失败立即
中止**，从而避免留下"处于原始价、未物化"的中间态。

为什么用 subprocess 而不是 import
--------------------------------
三个脚本都是 argparse CLI（`if __name__ == "__main__": main()`），且各自会
`sys.path` 注入项目根、持有 DuckDB 独占连接；用独立子进程执行语义最干净，
也避免在 Streamlit 进程里再开一条 DuckDB 连接。

🔴 关键：必须用**装了 duckdb 的系统 Python 3.12**
PATH 上的 `python` 是托管 3.13.12，**没有 duckdb**，子进程会直接 ModuleNotFoundError。
`resolve_python()` 优先返回 `SYSTEM_PYTHON`，找不到才退回 `sys.executable`。
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"

# 系统 Python 3.12（已装 duckdb）。不要依赖 PATH 上的 python。
SYSTEM_PYTHON = r"C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe"

# 每步保留的日志尾部行数（失败时回显给 UI）。
_TAIL_LINES = 40


@dataclass
class StepResult:
    """单步执行结果。"""

    index: int
    name: str
    script: str
    cmd: list[str]
    returncode: int
    duration_s: float
    tail: str  # 该步最后 _TAIL_LINES 行的合并文本

    @property
    def ok(self) -> bool:
        return self.returncode == 0


@dataclass
class PipelineResult:
    """整条流水线结果。"""

    ok: bool
    steps: list[StepResult] = field(default_factory=list)
    failed_step: str | None = None
    aborted: bool = False
    python: str = ""
    message: str = ""

    @property
    def last_tail(self) -> str:
        return self.steps[-1].tail if self.steps else self.message


def resolve_python() -> str:
    """返回用于跑 tools 脚本的解释器：优先系统 Python 3.12，退回当前解释器。"""
    p = Path(SYSTEM_PYTHON)
    return str(p) if p.exists() else sys.executable


def _probe_python(py: str) -> tuple[bool, str]:
    """预检解释器能否 import duckdb（PATH 上的托管 3.13 不能）。"""
    try:
        p = subprocess.run(
            [py, "-c", "import duckdb, sys; print(sys.version.split()[0])"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60,
        )
    except Exception as e:  # noqa: BLE001
        return False, f"无法执行解释器：{e}"
    if p.returncode != 0:
        return False, (p.stderr or p.stdout or "import duckdb 失败").strip()[:300]
    return True, (p.stdout or "").strip()


def build_steps(vipdoc: str | None = None, dry_run: bool = False) -> list[tuple[str, Path, list[str]]]:
    """构造三步命令（名称, 脚本路径, 附加参数）。顺序固定，不可颠倒。"""
    s1: list[str] = ["--dry-run"] if dry_run else []
    if vipdoc:
        s1 += ["--vipdoc", str(vipdoc)]

    s2: list[str] = ["--dry-run"] if dry_run else []

    s3: list[str] = ["--dry-run"] if dry_run else []
    # ③ 物化前**必须**用 --force：materialize_qfq 有"已物化即拒跑"的探测，而本流水线
    # 的第①步已保证库内是原始价（除权跳空必然复现），此处 --force 只绕过探测、
    # 不改变语义；若不加，当探测样本缺失时会误判为"已物化"而卡在第③步。
    s3 += ["--force"]

    return [
        ("① 重灌原始价（.day → daily_kline）", TOOLS / "rebuild_kline_from_tdx.py", s1),
        ("② 重算后复权因子（adjust_factor）", TOOLS / "build_adj_factor.py", s2),
        ("③ 物化前复权价（覆盖 daily_kline）", TOOLS / "materialize_qfq.py", s3),
    ]


def run_pipeline(
    vipdoc: str | None = None,
    dry_run: bool = False,
    python: str | None = None,
    on_step_start: Callable[[int, str, list[str]], None] | None = None,
    on_output: Callable[[int, str], None] | None = None,
    on_step_end: Callable[[int, int, float], None] | None = None,
) -> PipelineResult:
    """按序执行三步重建链，任一步失败立即中止。

    参数:
        vipdoc:        vipdoc 根目录（传给第①步的 --vipdoc；None=用脚本默认）
        dry_run:       只走通调用/参数/输出解析与失败捕获，不写库
        python:        指定解释器（默认 resolve_python()）
        on_step_start: fn(index, name, cmd)  —— 每步开始
        on_output:     fn(index, line)       —— 每输出一行
        on_step_end:   fn(index, returncode, duration_s) —— 每步结束

    返回:
        PipelineResult（ok / steps / failed_step / aborted / python / message）
    """
    py = python or resolve_python()

    ok_py, ver = _probe_python(py)
    if not ok_py:
        return PipelineResult(
            ok=False, aborted=True, python=py,
            failed_step="解释器预检",
            message="所选 Python 无法 import duckdb（PATH 上的托管 3.13 没有 duckdb）。"
                    f"\n解释器: {py}\n详情: {ver}",
        )

    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"

    results: list[StepResult] = []
    for i, (name, script, extra) in enumerate(build_steps(vipdoc=vipdoc, dry_run=dry_run)):
        if not script.exists():
            return PipelineResult(
                ok=False, steps=results, aborted=True, python=py, failed_step=name,
                message=f"脚本不存在：{script}",
            )
        cmd = [py, str(script), *extra]
        if on_step_start:
            on_step_start(i, name, cmd)

        t0 = time.perf_counter()
        tail: deque[str] = deque(maxlen=_TAIL_LINES)
        try:
            proc = subprocess.Popen(
                cmd, cwd=str(ROOT), env=env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
            )
            assert proc.stdout is not None
            for raw in proc.stdout:
                line = raw.rstrip("\r\n")
                tail.append(line)
                if on_output:
                    on_output(i, line)
            rc = proc.wait()
        except Exception as e:  # noqa: BLE001
            rc = -1
            tail.append(f"[pipeline] 子进程异常：{e}")

        dur = time.perf_counter() - t0
        results.append(StepResult(
            index=i, name=name, script=str(script), cmd=cmd,
            returncode=rc, duration_s=round(dur, 1), tail="\n".join(tail),
        ))
        if on_step_end:
            on_step_end(i, rc, round(dur, 1))

        if rc != 0:
            return PipelineResult(
                ok=False, steps=results, aborted=True, python=py, failed_step=name,
                message=f"第 {i + 1} 步「{name}」失败（退出码 {rc}），已中止；"
                        "数据库可能处于中间态，必须重跑本流水线直至成功。",
            )

    return PipelineResult(ok=True, steps=results, failed_step=None, aborted=False, python=py)


if __name__ == "__main__":
    # 便于命令行自检：python -m data.qfq_pipeline --dry-run
    import argparse

    ap = argparse.ArgumentParser(description="全库重建前复权（三步流水线自检）")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--vipdoc", default=None)
    a = ap.parse_args()

    r = run_pipeline(vipdoc=a.vipdoc, dry_run=a.dry_run,
                     on_output=lambda i, line: print(f"[{i}] {line}"))
    print(f"\nok={r.ok} aborted={r.aborted} failed_step={r.failed_step} python={r.python}")
    if r.message:
        print("message:", r.message)
    raise SystemExit(0 if r.ok else 1)
