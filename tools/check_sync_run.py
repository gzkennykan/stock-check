# -*- coding: utf-8 -*-
"""同步 run 的「收尾哨兵」：判断**最近一次 run 到底有没有跑完**。

为什么需要它（2026-10-16 事故）
------------------------------
那天的 run 崩在 akshare 第 1612 只，日志**止于 Python traceback**：
既没有 ``[FAILED] sync step ...``，也没有 ``[exit code]``。于是：

* ``sync_daily.bat`` 的 fail-fast 没有任何一行可打 —— 进程树直接没了；
* 后面的 (8) freshness 当然也没跑，**没有任何东西会报告"这次没跑完"**；
* 结果：``daily_kline`` 有 10-16，但 fund_flow / industry_spot / signal_records 全缺，
  静默了 11 天才被缺口审计发现。

现有巡检都只看**表里的日期**，看不出「这次 run 根本没结束」。所以单独做这个哨兵：
判据只有一条 —— 最近一次 run 段的末尾**必须**出现 ``[exit code] N``。

退出码
------
* 0 —— 收尾且 exit code = 0
* 4 —— **未收尾**（段内没有 ``[exit code]``：进程被中断 / 硬崩 / 窗口被关）
* 5 —— 收尾了但 exit code != 0（`[FAILED] sync step ...` 会一并打印）
* 6 —— 日志文件缺失或没有任何 run

用法
----
    python tools/check_sync_run.py
    python tools/check_sync_run.py --log logs/sync_daily.log
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

EXIT_OK = 0
EXIT_UNFINISHED = 4
EXIT_NONZERO = 5
EXIT_NO_LOG = 6

DEFAULT_LOG = _ROOT / "logs" / "sync_daily.log"

_EXIT_RE = re.compile(r"\[exit code\]\s*(-?\d+)")
_START = "======= start"


def analyze(lines: list[str]) -> dict:
    """从日志行里解析**最近一次** run 的收尾状态。

    返回 ``{"found", "start", "finished", "exit_code", "failed_step", "tail"}``。
    """
    clean = [ln.replace("\r", "").strip() for ln in lines]
    starts = [i for i, ln in enumerate(clean) if ln.startswith(_START)]
    if not starts:
        return {"found": False}

    block = clean[starts[-1]:]
    block = [ln for ln in block if ln]          # 去掉空行，便于取尾部

    exit_code = None
    finished = False
    for ln in reversed(block):
        m = _EXIT_RE.search(ln)
        if m:
            exit_code = int(m.group(1))
            finished = True
            break

    failed = next((ln for ln in reversed(block) if ln.startswith("[FAILED]")), None)
    return {
        "found": True,
        "start": block[0] if block else "",
        "finished": finished,
        "exit_code": exit_code,
        "failed_step": failed,
        "tail": block[-3:] if block else [],
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="同步 run 收尾哨兵")
    ap.add_argument("--log", default="", help="日志路径（默认 logs/sync_daily.log）")
    a = ap.parse_args(argv)

    path = Path(a.log) if a.log else DEFAULT_LOG
    if not path.exists():
        print(f"[sync_run] NO LOG: {path}")
        return EXIT_NO_LOG

    lines = path.read_text(encoding="utf-8", errors="replace").split("\n")
    info = analyze(lines)
    if not info["found"]:
        print(f"[sync_run] NO RUN: 日志里没有任何 '{_START}' 行（{path}）")
        return EXIT_NO_LOG

    print(f"[sync_run] run  = {info['start']}")

    if not info["finished"]:
        print("[sync_run] NOT FINISHED: 该次 run 段内没有 [exit code] 行")
        print("           ⇒ 进程被中断/硬崩/窗口被关，(1) 之后各步可能全没跑。")
        if info["failed_step"]:
            print(f"[sync_run] 末条失败标记: {info['failed_step']}")
        for ln in info["tail"]:
            print(f"           | {ln[:150]}")
        return EXIT_UNFINISHED

    print(f"[sync_run] exit = {info['exit_code']}")
    if info["failed_step"]:
        print(f"[sync_run] 失败步骤: {info['failed_step']}")
    if info["exit_code"] != 0:
        print("[sync_run] 收尾但非零 —— 按 [FAILED] 那行定位失败步骤")
        return EXIT_NONZERO

    print("[sync_run] OK: 最近一次 run 正常收尾")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
