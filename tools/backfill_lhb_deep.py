# -*- coding: utf-8 -*-
"""``lhb_daily`` **深度**回补（一次性历史回填，不属于每日链路）。

与 ``tools/sync_market_extras.py::_run_lhb`` 的分工
--------------------------------------------------
* ``_run_lhb``：每日链路用，``_LHB_BACKFILL_MAX_DAYS = 30`` —— 只补**最近 30 个
  交易日**的空洞（每天跑，不该横扫 1200 天）。这是**有意的**窗口限制。
* 本工具：**一次性**把整个 ``daily_kline`` 交易日历内缺失的日子补齐。
  2026-10-17 实测：新浪 ``stock_lhb_detail_daily_sina`` 能回溯到 **2021 年及更早**
  （2021-08-02 / 2022-02-08 / 2025-10-10 均返回 80~120 行）⇒ 所谓「30 天窗口外
  缺口 1226 天」是**自设上限**，不是上游限制。当日实测 1260/1260 天补齐（79,395 行）。

🔴 为什么**不能**直接用 ``lhb.get_lhb_daily()``
---------------------------------------------
``get_lhb_daily`` 在取到当日榜后还会 merge 两张**没有 date 参数**的表：

* ``_fetch_lhb_ggtj_sina("5")`` —— **5 日**上榜统计（恒返回「当前」滚动窗口）；
* ``_fetch_lhb_jgmx_sina()`` —— 机构席位明细（同样无日期参数）。

回补 2021 年的日子时若走这条路径，会把**今天的 5 日统计贴到 2021 年的行上**
（前视污染 + 口径混淆）。故本工具**只调用日期精确的**
``lhb._fetch_lhb_daily_sina(date)``，5 日统计列（``onboard_days`` / ``accum_buy`` /
``accum_sell`` / ``net_buy`` / ``*_seat_count`` / ``inst_buy`` / ``inst_sell``）
在历史行上保持 **NULL** —— NULL 是诚实，贴错数据是污染。

设计要点
--------
* **按批写库**（默认 40 天/批）：``insert_lhb_daily`` 每次都要扫全表做去重，
  逐日调用会让 1200 天 = 1200 次全表扫。
* **增量落盘**：每天一行 JSONL（``--log``），中断可续；记为 ``empty`` 的日子
  重跑时不再重试（避免天天重复打空请求）。
* **熔断**：连续 10 次取数异常 → 停止（区分「被限流」与「代码坏了」）。
* **预算**：``--max-seconds`` 默认 540s，够一次 500+ 天；超预算时**当前批丢弃**
  （下次重取），不会留下半批脏数据。

用法
----
    python -m tools.backfill_lhb_deep --limit 5          # 试跑 5 天
    python -m tools.backfill_lhb_deep --max-seconds 520  # 反复跑，自动跳过已补日
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Callable, Iterable, Sequence
from datetime import date
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_BREAKER = 4

#: 连续取数异常达到该阈值即熔断（区分「被限流」与「代码坏了」）。
_BREAKER_THRESHOLD = 10
#: 每批写库的天数（把 1200 次全表扫降到 30 次）。
_DEFAULT_BATCH = 40
#: 默认日志（增量、可续）。放仓库外的临时目录，避免污染工作区。
_DEFAULT_LOG = Path(os.environ.get("TEMP", ".")) / "lhb_deep_backfill.jsonl"


def _read_empty_dates(log_path: Path) -> set[str]:
    """从 JSONL 日志里读回「已确认无数据」的日期集合（重跑时不再重试）。"""
    if not log_path.exists():
        return set()
    out: set[str] = set()
    with open(log_path, encoding="utf-8") as f:
        for line in f:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("status") == "empty" and rec.get("date"):
                out.add(str(rec["date"]))
    return out


def missing_dates(log_path: Path | None = None) -> list[date]:
    """``daily_kline`` 交易日历中 ``lhb_daily`` 尚未覆盖的日子（升序）。"""
    import data.database as dbmod

    conn = dbmod.get_connection(read_only=True)
    try:
        calendar = [r[0] for r in conn.execute(
            "SELECT DISTINCT trade_date FROM daily_kline WHERE trade_date IS NOT NULL "
            "ORDER BY trade_date").fetchall() if r[0] is not None]
        have = {r[0] for r in conn.execute(
            "SELECT DISTINCT trade_date FROM lhb_daily").fetchall() if r[0] is not None}
    finally:
        conn.close()
    tried = _read_empty_dates(log_path) if log_path is not None else set()
    return [d for d in calendar
            if d not in have and d.isoformat() not in tried]


def backfill(
    dates: Sequence[date],
    *,
    fetch: Callable[[str], object] | None = None,
    insert: Callable[[object], int] | None = None,
    batch: int = _DEFAULT_BATCH,
    max_seconds: float = 540.0,
    log_path: Path | None = None,
    clock: Callable[[], float] = time.time,
    log_sink: Callable[[str], None] | None = None,
) -> dict:
    """回补 ``dates``；返回 ``{days, rows, empty, errors, stopped}``（**纯编排**，可单测）。

    :param fetch: 单日取数函数，签名 ``(YYYYMMDD) -> DataFrame``；默认
        ``data.lhb._fetch_lhb_daily_sina``（**日期精确**，绝不走 ``get_lhb_daily``）。
    :param insert: 写库函数，签名 ``(df) -> 写入行数``；默认 ``data.database.insert_lhb_daily``。
    :param log_path: 逐日增量日志（JSONL）；``None`` 则不落盘。
    :param clock: 时钟（单测注入假时钟以验证预算/熔断）。
    :param log_sink: 行级输出回调（默认 stdout）。
    """
    if fetch is None or insert is None:
        import data.database as dbmod
        import data.lhb as lhb

        fetch = fetch or lhb._fetch_lhb_daily_sina            # noqa: SLF001 - 有意只用日期精确取数
        insert = insert or dbmod.insert_lhb_daily

    import pandas as pd

    say = log_sink or print
    t_start = clock()
    days = rows = empties = 0
    errors: list[dict] = []
    consec_fail = 0
    stopped = "done"
    logf = open(log_path, "a", encoding="utf-8") if log_path else None

    def _log(rec: dict) -> None:
        if logf:
            logf.write(json.dumps(rec, ensure_ascii=False) + "\n")
            logf.flush()

    try:
        for i in range(0, len(dates), batch):
            chunk = dates[i:i + batch]
            frames = []
            for d in chunk:
                if clock() - t_start > max_seconds:
                    stopped = "budget"
                    say(f"[stop] 达到 --max-seconds 预算，已处理 {days} 天")
                    return {"days": days, "rows": rows, "empty": empties,
                            "errors": errors, "stopped": stopped}
                t0 = clock()
                try:
                    df = fetch(d.strftime("%Y%m%d"))
                except Exception as e:                     # noqa: BLE001 - 单日失败不拖垮
                    consec_fail += 1
                    errors.append({"date": d.isoformat(), "err": repr(e)[:200]})
                    _log({"date": d.isoformat(), "status": "error", "err": repr(e)[:200]})
                    if consec_fail >= _BREAKER_THRESHOLD:
                        stopped = "breaker"
                        say(f"[breaker] 连续失败 {consec_fail} 次 → 停止")
                        return {"days": days, "rows": rows, "empty": empties,
                                "errors": errors, "stopped": stopped}
                    continue
                consec_fail = 0
                days += 1
                if df is None or len(df) == 0:
                    empties += 1
                    _log({"date": d.isoformat(), "status": "empty",
                          "sec": round(clock() - t0, 2)})
                    continue
                df = df.copy()
                df["date"] = d
                frames.append(df)
            if frames:
                n = insert(pd.concat(frames, ignore_index=True))
                rows += int(n)
                for f in frames:
                    _log({"date": pd.Timestamp(f["date"].iloc[0]).date().isoformat(),
                          "status": "ok", "rows": len(f)})
                say(f"  批次 {chunk[0]}~{chunk[-1]}: {len(frames)} 天有数据, "
                    f"写库 {n} 行 (累计 {rows} 行)")
            else:
                say(f"  批次 {chunk[0]}~{chunk[-1]}: 全部空/失败")
    finally:
        if logf:
            logf.close()
    return {"days": days, "rows": rows, "empty": empties,
            "errors": errors, "stopped": stopped}


def main(argv: Iterable[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="backfill_lhb_deep",
        description="lhb_daily 深度回补（只走日期精确接口；5 日统计列保持 NULL）")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 个缺失日（试跑）")
    ap.add_argument("--batch", type=int, default=_DEFAULT_BATCH)
    ap.add_argument("--max-seconds", type=float, default=540.0)
    ap.add_argument("--log", default=str(_DEFAULT_LOG), help="逐日增量日志（JSONL）")
    args = ap.parse_args(list(argv) if argv is not None else None)

    log_path = Path(args.log)
    todo = missing_dates(log_path)
    if args.limit:
        todo = todo[:args.limit]
    if not todo:
        print("[backfill_lhb_deep] 无缺失日（日历已全覆盖）")
        return EXIT_OK
    print(f"[backfill_lhb_deep] 待补 {len(todo)} 天 ({todo[0]} ~ {todo[-1]})")

    t0 = time.time()
    res = backfill(todo, batch=args.batch, max_seconds=args.max_seconds,
                   log_path=log_path)
    print("[backfill_lhb_deep] %d 天 / 写库 %d 行 / 空 %d / 失败 %d / 结束=%s / %.0fs"
          % (res["days"], res["rows"], res["empty"], len(res["errors"]),
             res["stopped"], time.time() - t0))
    return EXIT_BREAKER if res["stopped"] == "breaker" else EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
