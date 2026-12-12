"""每日同步链的**外部看护**：跑 `sync_daily.bat`，没写完就再跑一次。

## 为什么需要它
2026-09-28 起 `logs/sync_daily.log` 里累计 **13 次** `Fatal Python error`
（`PyEval_SaveThread ... the GIL is released`），散在 6 个模块（ssl / database /
windows_events / preflight_db / check_tdx_freshness / refresh_qfq），时刻遍布全天。
其中 **2026-12-04 18:01** 那次把**整条 bat 一起带走**——日志里连 `[exit code]` 都没有，
当日数据完全没入库，靠 19:00 自动化发告警邮件才发现。

计划任务直接调 `sync_daily.bat` 时，这种「整棵进程树死亡」没有任何自愈机会。
本模块把入口改成「跑一次 → 检查是否完整收尾 → 不完整则再跑一次（默认 1 次）」。

## 🔴 判据只认日志，不认 returncode
崩溃时 cmd 的退出码可能是 0/1，无法区分「跑完了但某步失败」与「根本没跑完」。
唯一可靠信号：**该次 run 段落内是否出现 `[exit code] <code>`**。

## 用法
    python tools/sync_guard.py                # 看护跑一次（失败自动重试 1 次）
    python tools/sync_guard.py --max-retries 2
    python tools/sync_guard.py --dry-run      # 只分析现有日志，不跑 bat

退出码：0 = 最后一次 run `[exit code]` 为 0；
        1 = 最后一次 run 收尾但非 0；
        9 = 连续 N 次都没收尾（崩溃未被重试救回）；
        2 = 前置条件不满足（bat 不存在）。
"""
from __future__ import annotations

import argparse
import re
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BAT = ROOT / "sync_daily.bat"
LOG = ROOT / "logs" / "sync_daily.log"

_START_RE = re.compile(r"=+\s*start\s")
_EXIT_RE = re.compile(r"\[exit code\]\s*(\d+)")


def split_runs(text: str) -> list[str]:
    """按 `======= start ...` 切分日志，返回每次 run 的文本（不含 start 之前的前言）。"""
    parts = _START_RE.split(text)
    return parts[1:] if len(parts) > 1 else []


def last_run(text: str) -> str:
    """返回最后一段 run 的文本；无 run 返回空串。"""
    runs = split_runs(text)
    return runs[-1] if runs else ""


def run_completed(text: str) -> bool:
    """最后一段 run 是否**收尾**（出现 `[exit code]`）。"""
    return bool(_EXIT_RE.search(last_run(text)))


def run_exit_code(text: str) -> int | None:
    """最后一段 run 的退出码；未收尾返回 None。"""
    m = _EXIT_RE.search(last_run(text))
    return int(m.group(1)) if m else None


def _log_size() -> int:
    try:
        return LOG.stat().st_size
    except OSError:
        return 0


def _read_from(offset: int) -> str:
    try:
        with open(LOG, "rb") as f:
            f.seek(offset)
            return f.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _run_bat(extra_args: list[str], timeout: float) -> int:
    """跑一次 bat，返回其 returncode（仅用于记录，判据看日志）。"""
    cmd = [str(BAT)] + extra_args
    t0 = time.time()
    try:
        proc = subprocess.run(cmd, cwd=str(ROOT), timeout=timeout, check=False)
        rc = proc.returncode
    except subprocess.TimeoutExpired:
        rc = -1
        print(f"[guard] TIMEOUT: bat 超过 {timeout:.0f}s 未返回", flush=True)
    print(f"[guard] bat 返回 rc={rc}  耗时 {time.time() - t0:.0f}s", flush=True)
    return rc


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="每日同步链外部看护（崩溃自动重试）")
    ap.add_argument("--max-retries", type=int, default=1,
                    help="未收尾时的重试次数（默认 1，即最多跑 2 次）")
    ap.add_argument("--timeout", type=float, default=3600.0,
                    help="单次 bat 超时秒数（默认 3600；preflight 等锁最长 1800s）")
    ap.add_argument("--dry-run", action="store_true",
                    help="只分析现有日志，不执行 bat")
    ap.add_argument("--bat", default=str(BAT), help="被测 bat 路径")
    # 🔴 必须用 parse_known_args：计划任务的 Arguments 带 --scheduled，
    #    而 argparse 会把它当成"未知参数"直接报错退出（rc=2），
    #    导致「看护进程每晚自杀」——2026-12-12 端到端验证时抓到。
    args, passthrough = ap.parse_known_args(argv)

    if args.dry_run:
        text = _read_from(0)
        print(f"[guard] dry-run: 共 {len(split_runs(text))} 次 run")
        print(f"[guard] 最后一次收尾={run_completed(text)}  exit={run_exit_code(text)}")
        return 0 if run_completed(text) else 9

    if not Path(args.bat).exists():
        print(f"[guard] FATAL: bat 不存在 {args.bat}", flush=True)
        return 2

    extra = list(passthrough)
    attempts = max(0, int(args.max_retries)) + 1
    for i in range(attempts):
        if i:
            print(f"[guard] 第 {i} 次重试（上次未检测到 [exit code]）", flush=True)
        offset = _log_size()
        _run_bat(extra, args.timeout)
        seg = _read_from(offset)
        if run_completed(seg):
            code = run_exit_code(seg)
            print(f"[guard] 收尾 OK: exit={code}", flush=True)
            return 0 if code == 0 else 1
        tail = seg.strip().splitlines()[-1] if seg.strip() else "(日志无新增)"
        print(f"[guard] 未收尾（末行: {tail[:120]}）", flush=True)

    print(f"[guard] FATAL: 连续 {attempts} 次未收尾，需人工介入", flush=True)
    return 9


if __name__ == "__main__":
    raise SystemExit(main())
