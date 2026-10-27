# -*- coding: utf-8 -*-
"""AKShare 补数步骤的「危险降级」包装器：TDX 已导全时，akshare 崩了不该拖死整条链。

为什么需要它（2026-10-16 事故）
------------------------------
那天的 18:42 那次 run 崩在 akshare 逐只循环的第 1612 只：

    [1612/5237] 300126  +1Fatal Python error: PyEval_SaveThread: the function must be
    called with the GIL held, after Python initialization and before Python finalization
    （栈顶是 ssl.py read ← akshare 的逐只 HTTP）

而 ``sync_daily.bat`` 每步后都是 ``if errorlevel 1 goto :SYNC_FAIL``，于是
(3) refresh_qfq / (3.5) fund_flow / (5) signals / (7) extras / (8) freshness **全不跑**。
结果是 daily_kline 有 10-16，但 fund_flow / industry_spot / signal_records 全缺，
**且没有任何告警**（日志止于 traceback，连 [exit code] 都没有）。

职责边界（为什么不能无脑容忍）
------------------------------
TDX 是主源（本地 .day，2~3 分钟全市场）；akshare 只是**补 TDX 没有的那部分**。
所以判据不是「akshare 有没有报错」，而是「**当天的行情到底齐不齐**」：

* 当日 ``daily_kline`` 行数 >= 前一交易日的 95% → 当日已完整 ⇒ 容忍 akshare 崩溃，链继续；
* 否则 → 真的缺数据，照旧失败（返回 4），让 (3) 之后的步骤别在残缺数据上继续跑。

这个包装器既保住「宁可失败也不写坏数据」，又把「一次 HTTP 抽风拖死整条链」摘掉。

退出码
------
* 0 —— akshare 成功；或 akshare 失败但当日行情已完整（容忍）
* 4 —— akshare 失败且当日行情不完整；或无法判定（读不了库）
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

EXIT_OK = 0
EXIT_INCOMPLETE = 4

DEFAULT_THRESHOLD = 0.95
AKSHARE_ARGS = ["-m", "data.sync", "--source", "akshare", "-n", "3", "--skip-closed"]


def judge_tolerance(rows_today: int, rows_prev: int,
                    threshold: float = DEFAULT_THRESHOLD) -> tuple[bool, str]:
    """当日行情是否已完整到「可以容忍 akshare 崩溃」。纯函数，便于证伪。

    用**前一交易日的行数**做基准而不是硬编码 5000：退市/新股会让总量缓慢漂移，
    硬编码阈值迟早要么误报要么漏报。
    """
    if rows_today <= 0:
        return False, "当日无任何行情行"
    if rows_prev <= 0:
        return False, "前一交易日无行数可比（无法判定）"
    frac = rows_today / rows_prev
    if frac >= threshold:
        return True, f"当日 {rows_today} 行 / 前日 {rows_prev} 行 = {frac:.2%} ≥ {threshold:.0%}"
    return False, f"当日 {rows_today} 行 / 前日 {rows_prev} 行 = {frac:.2%} < {threshold:.0%}"


def _coverage(db_path: Path) -> tuple[int, int]:
    """返回 (当日行数, 前一交易日行数)。读不了库直接抛。"""
    import duckdb

    con = duckdb.connect(str(db_path), read_only=True)
    try:
        dates = [r[0] for r in con.execute(
            "SELECT DISTINCT trade_date FROM daily_kline "
            "WHERE trade_date IS NOT NULL ORDER BY trade_date DESC LIMIT 2").fetchall()]
        if not dates:
            return 0, 0
        today = dates[0]
        n_today = con.execute(
            "SELECT COUNT(*) FROM daily_kline WHERE trade_date = ?", [today]).fetchone()[0]
        n_prev = 0
        if len(dates) > 1:
            n_prev = con.execute(
                "SELECT COUNT(*) FROM daily_kline WHERE trade_date = ?",
                [dates[1]]).fetchone()[0]
        return int(n_today), int(n_prev)
    finally:
        con.close()


def run_child(argv: list[str] | None = None) -> int:
    """跑 akshare 子进程，输出直通父进程（bat 已把 stdout 重定向进日志）。"""
    cmd = [sys.executable, *(argv or AKSHARE_ARGS)]
    print(f"[akshare_step] 启动: {' '.join(cmd[1:])}", flush=True)
    try:
        return subprocess.run(cmd, cwd=str(_ROOT)).returncode
    except KeyboardInterrupt:
        raise
    except Exception as exc:  # noqa: BLE001 - 起不来也算失败，交给上层判定
        print(f"[akshare_step] 子进程无法启动：{type(exc).__name__}: {exc}", flush=True)
        return -1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="akshare 补数步骤的降级包装器")
    ap.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD,
                    help="当日行数 / 前日行数 的容忍阈值（默认 0.95）")
    ap.add_argument("--skip-run", action="store_true",
                    help="不跑子进程，只做判定（排查用）")
    a = ap.parse_args(argv)

    rc = 0 if a.skip_run else run_child()
    if rc == 0:
        print("[akshare_step] OK: akshare 段正常结束")
        return EXIT_OK

    print(f"[akshare_step] 子进程退出码 {rc}（Python 硬崩常见 3221225786 / -1073740791）")

    try:
        import config
        db = Path(config.DB_PATH)
        rows_today, rows_prev = _coverage(db)
    except Exception as exc:  # noqa: BLE001 - 读不了库就无法判定，按失败处理
        print(f"[akshare_step] FAIL: 无法读取库做判定（{type(exc).__name__}: {exc}）")
        return EXIT_INCOMPLETE

    ok, why = judge_tolerance(rows_today, rows_prev, a.threshold)
    if ok:
        print(f"[akshare_step] WARN: akshare 段失败，但当日行情已完整 → 容忍，链继续（{why}）")
        return EXIT_OK

    print(f"[akshare_step] FAIL: 当日行情不完整，不能继续（{why}）")
    return EXIT_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())
