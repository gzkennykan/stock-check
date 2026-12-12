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

## 🔴 三条预算铁律（2026-12-12 复核新增；缺一条，看护就会在最需要它的日子失效）

1. **单次 bat 超时必须覆盖单次链的最坏耗时**，否则看护自己会把一条正常的长链掐死。
   最坏耗时 = ``preflight_db`` 有界等待 1800s + ``check_tdx_freshness`` 有界等待 1800s
   + 常规作业约 190s（实测 12-11：18:00:01 起跑、备份落盘 18:03:08）
   + akshare 补缺最坏约 3200s（5000+ 只 × 每只 sleep 0.15s + HTTP 约 0.5s）≈ **7000s**
   ⇒ 默认取 **7200s**。旧值 3600s 短于该上界，等于给正常长链埋雷。

2. **超时不是崩溃，超时后不许重试**。
   超时意味着「等锁 / 等通达信下载」这类**外部条件仍未满足**，原样重跑只会把同样的
   等待再做一遍并烧掉双倍预算。超时直接返回 **rc=8**，交人工。

3. **超时必须杀整棵进程树**（``taskkill /T /F``），不能只杀直接子进程。
   `subprocess` 的 timeout 只 terminate 直接子进程（cmd.exe），它派生的 python
   子进程会变成**孤儿继续独占 DuckDB**（本项目已踩过：杀 python 子进程不连带杀 bat
   的其它子进程，孤儿 `refresh_qfq` 继续占库，导致后续操作全被锁）。
   孤儿不杀，重试的 ``preflight_db`` 必然再等满 1800s 再失败。

## 🔴 计划任务时限必须 ≥ 看护总预算（`tests/test_sync_guard.py` 有守卫）
``StockSystemDailySync.xml`` 的 ``ExecutionTimeLimit`` 从**任务启动**计时，且
``AllowHardTerminate=true`` ⇒ 到点**硬杀整棵 guard 进程树**，连 ``[guard] TIMEOUT``
都来不及打印，**重试永远不会发生**，日志里只留下一个「无 ``[exit code]``」的 run ——
正是本模块要解决的那个症状，只是凶手换成了调度器自己。
看护总预算默认 14400s（2 × 7200s），故 XML 必须 ≥ 该值；现取 **PT5H**（18000s，留 1h 余量）。

## 用法
    python tools/sync_guard.py                # 看护跑一次（失败自动重试 1 次）
    python tools/sync_guard.py --max-retries 2
    python tools/sync_guard.py --dry-run      # 只分析现有日志，不跑 bat

退出码：0 = 最后一次 run `[exit code]` 为 0；
        1 = 最后一次 run 收尾但非 0；
        2 = 前置条件不满足（bat 不存在）；
        8 = 单次 bat 超时（已杀进程树，**不重试**，需人工介入）；
        9 = 连续 N 次都没收尾（崩溃未被重试救回），或剩余预算不够再跑一次。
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

#: 单次 bat 的超时上界。见模块文档「预算铁律 1」：必须 ≥ 单次链最坏耗时（≈7000s）。
DEFAULT_ATTEMPT_TIMEOUT = 7200.0

#: 看护总预算（秒）。计划任务的 ExecutionTimeLimit 必须 ≥ 本值，见「预算铁律 3」。
DEFAULT_TOTAL_BUDGET = 14400.0

#: 杀进程树后等待其退出的宽限秒数。
_KILL_GRACE = 30.0

_START_RE = re.compile(r"=+\s*start\s")
_EXIT_RE = re.compile(r"\[exit code\]\s*(\d+)")

EXIT_OK = 0
EXIT_COMPLETED_NONZERO = 1
EXIT_NO_BAT = 2
EXIT_TIMEOUT = 8
EXIT_NOT_FINISHED = 9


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


def budget_allows(elapsed: float, attempt_timeout: float,
                  total_budget: float) -> tuple[bool, str]:
    """剩余预算是否还够**完整**跑一次 bat。纯函数，便于证伪。

    🔴 判据是「够跑满一次」而不是「还有剩余」：只够跑一半就开跑，等于把链掐在半路，
    既写不进完整数据，又白烧掉剩余预算，还会让日志多一段无 `[exit code]` 的残缺 run。
    """
    remaining = total_budget - elapsed
    if remaining >= attempt_timeout:
        return True, f"剩余 {remaining:.0f}s ≥ 单次上限 {attempt_timeout:.0f}s"
    return False, (f"剩余 {remaining:.0f}s < 单次上限 {attempt_timeout:.0f}s，"
                   f"不够完整再跑一次")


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


def kill_tree(pid: int) -> None:
    """杀**整棵**进程树。``/T`` 带上全部子孙，``/F`` 强制。

    🔴 不能只 ``proc.kill()``：那只杀直接子进程（cmd.exe），它派生的 python
    子进程会变成孤儿继续独占 DuckDB，重试的 preflight 必然再等满 1800s 再失败。
    杀不掉也要如实打印，不静默吞掉。
    """
    try:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)],
                       capture_output=True, timeout=60, check=False)
    except Exception as exc:  # noqa: BLE001 - 杀不掉必须可见
        print(f"[guard] WARN: 杀进程树失败 pid={pid}: {type(exc).__name__}: {exc}",
              flush=True)


def _run_bat(extra_args: list[str], timeout: float) -> tuple[int, bool]:
    """跑一次 bat，返回 ``(returncode, timed_out)``。

    ``returncode`` 仅用于记录，**判据看日志**；``timed_out`` 用于区分
    「超时（不重试，rc=8）」与「崩溃（重试）」。
    """
    cmd = [str(BAT)] + extra_args
    t0 = time.time()
    proc = subprocess.Popen(cmd, cwd=str(ROOT))
    timed_out = False
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        print(f"[guard] TIMEOUT: bat 超过 {timeout:.0f}s 未返回，杀整棵进程树 "
              f"pid={proc.pid}", flush=True)
        kill_tree(proc.pid)
        try:
            proc.wait(timeout=_KILL_GRACE)
        except subprocess.TimeoutExpired:
            print(f"[guard] WARN: 进程树 {proc.pid} 在 {_KILL_GRACE:.0f}s 内未退出",
                  flush=True)
        rc = -1
    print(f"[guard] bat 返回 rc={rc}  耗时 {time.time() - t0:.0f}s"
          + ("（超时）" if timed_out else ""), flush=True)
    return rc, timed_out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="每日同步链外部看护（崩溃自动重试）")
    ap.add_argument("--max-retries", type=int, default=1,
                    help="未收尾时的重试次数（默认 1，即最多跑 2 次）")
    ap.add_argument("--timeout", type=float, default=DEFAULT_ATTEMPT_TIMEOUT,
                    help=f"单次 bat 超时秒数（默认 {DEFAULT_ATTEMPT_TIMEOUT:.0f}；"
                         "必须 ≥ 单次链最坏耗时 ≈7000s，见模块文档预算铁律 1）")
    ap.add_argument("--total-budget", type=float, default=DEFAULT_TOTAL_BUDGET,
                    help=f"看护总预算秒数（默认 {DEFAULT_TOTAL_BUDGET:.0f}）；"
                         "计划任务 ExecutionTimeLimit 必须 ≥ 本值")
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
        return EXIT_OK if run_completed(text) else EXIT_NOT_FINISHED

    if not Path(args.bat).exists():
        print(f"[guard] FATAL: bat 不存在 {args.bat}", flush=True)
        return EXIT_NO_BAT

    extra = list(passthrough)
    attempts = max(0, int(args.max_retries)) + 1
    t_start = time.time()
    for i in range(attempts):
        if i:
            print(f"[guard] 第 {i} 次重试（上次未检测到 [exit code]）", flush=True)
            ok, why = budget_allows(time.time() - t_start, args.timeout,
                                    args.total_budget)
            if not ok:
                print(f"[guard] FATAL: 预算不足，放弃重试（{why}）", flush=True)
                return EXIT_NOT_FINISHED
            print(f"[guard] 预算检查通过（{why}）", flush=True)

        offset = _log_size()
        _rc, timed_out = _run_bat(extra, args.timeout)
        seg = _read_from(offset)
        # 🔴 先判收尾再判超时：bat 可能在超时判定的同一瞬间刚好写完 [exit code]，
        #    那种情况必须算成功，否则会把一次正常收尾误判成超时。
        if run_completed(seg):
            code = run_exit_code(seg)
            print(f"[guard] 收尾 OK: exit={code}", flush=True)
            return EXIT_OK if code == 0 else EXIT_COMPLETED_NONZERO
        if timed_out:
            print("[guard] FATAL: 单次 bat 超时且未收尾；外部条件（等锁 / 等通达信下载）"
                  "未满足，重试无意义 → 不重试，需人工介入", flush=True)
            return EXIT_TIMEOUT
        tail = seg.strip().splitlines()[-1] if seg.strip() else "(日志无新增)"
        print(f"[guard] 未收尾（末行: {tail[:120]}）", flush=True)

    print(f"[guard] FATAL: 连续 {attempts} 次未收尾，需人工介入", flush=True)
    return EXIT_NOT_FINISHED


if __name__ == "__main__":
    raise SystemExit(main())
