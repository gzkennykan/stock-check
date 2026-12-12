# -*- coding: utf-8 -*-
"""上游 .day 新鲜度守卫 —— 确认通达信已下载到「今日」，再跑整条同步链。

为什么需要这一步（2026-10-23 事故）
----------------------------------
计划任务 18:00 启动 ``sync_daily.bat``，而用户 18:02 才在通达信点完「盘后数据下载」。
于是 ``data.sync`` 边下边读：一部分股票读到新 bar、一部分还是昨天的，
当日最终只入库 **1,058 行**（正常约 5,219），而链尾依旧打印 ``[exit code] 0``。
**"链跑完了" ≠ "数据完整"**，这是最危险的一种失败：静默、且链尾是绿的。

判据为什么用指数而不是个股
--------------------------
指数（上证/深成/创业板）在**每个交易日必有 bar**；个股会停牌、会退市，
用个股判新鲜度必然误报。所以只看 ``sh000001 / sz399001 / sz399006`` 三只指数的
末根 bar，且取**最小值**（任一指数落后即视为整包未下完）。

行为（有界等待 → 宁可失败也不写不完整的一天）
--------------------------------------------
1. 周末 / 未收盘（默认 15:00 前）/ 非交易日  → 直接跳过，退出码 0；
2. 末根 bar >= 今日                        → 通过，退出码 0；
3. 否则有界等待（默认 1800s，每 30s 重试），等用户下载完自愈；
4. 超时仍是旧数据                          → **退出码 4 拦下整条链**。

等待窗为什么从 600s 提到 1800s（2026-11-30 事故）
------------------------------------------------
那天 18:00:02 起跑，等满 600s（≈18:10:02）后判 STALE、``[exit code] 1`` 拦下整链，
而通达信实际在 **18:27:49** 才写完盘后数据 —— 比等待窗晚 17 分钟。
用户习惯是 16:00 之后才下载、且不保证 16:30 前完成，600s 在任何「18:10 之后才下完」
的日子都会结构性失败（结果不是数据错，而是整链白跑 + 哨兵持续红灯）。
1800s 与 ``preflight_db.py`` 的上限对齐，两者都是「等外部的人/进程，而不是等结果」。

与 ``preflight_db.py`` 的分工：那个管「库被应用独占」，这个管「上游数据没下完」。
两件事，分开测。

退出码
------
* 0 —— 新鲜 / 无需检查（周末、未收盘、非交易日）
* 4 —— 上游陈旧（.day 末根 < 今日），已超时
* 6 —— 致命：vipdoc 目录不存在，或三只指数的 .day 都读不出来

用法
----
    python tools/check_tdx_freshness.py                      # 默认：最长等 1800s
    python tools/check_tdx_freshness.py --wait-seconds 0     # 不等待，立即判定
    python tools/check_tdx_freshness.py --date 2026-10-26    # 指定期望日期（补跑/排查）
    python tools/check_tdx_freshness.py --no-calendar        # 不联网，按工作日近似判定
"""
from __future__ import annotations

import argparse
import json
import sys
import time as _time
from datetime import date, datetime, time as dtime
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import config  # noqa: E402
from data.tdx_reader import parse_day_file_tail  # noqa: E402

EXIT_OK = 0
EXIT_STALE = 4
EXIT_FATAL = 6

#: 只用指数判新鲜度：每个交易日必有 bar（个股会停牌/退市 → 必误报）
INDEX_FILES: tuple[str, ...] = (
    "sh/lday/sh000001.day",   # 上证指数
    "sz/lday/sz399001.day",   # 深证成指
    "sz/lday/sz399006.day",   # 创业板指
)

#: 收盘时间：此之前今日 bar 本就不该存在（盘中手动跑本脚本不算故障）
MARKET_CLOSE = dtime(15, 0)

#: 交易日历缓存（akshare 一次 ~6s，每天只需取一次）
CALENDAR_CACHE = _ROOT / "data_cache" / "trade_calendar.json"
_CALENDAR_MAX_AGE_DAYS = 30


# ─────────────────────────── 读取 .day ───────────────────────────
def last_bar_date(path: Path) -> date | None:
    """读 .day 末根 bar 的日期；文件缺失/为空/解析失败一律返回 None。"""
    try:
        if not path.exists() or path.stat().st_size <= 0:
            return None
        tail = parse_day_file_tail(path, 1)
        if tail is None or tail.empty:
            return None
        idx = tail.index[-1]
        return idx.date() if hasattr(idx, "date") else idx
    except Exception:
        # 通达信正在写入时可能读到半条记录 —— 视为「还没好」，不抛
        return None


def read_index_bars(vipdoc: Path) -> dict[str, date | None]:
    return {rel.split("/")[-1]: last_bar_date(vipdoc / rel) for rel in INDEX_FILES}


# ─────────────────────── 交易日历（带缓存/可降级）───────────────────────
def _load_calendar_cache(today: date) -> set[date] | None:
    """读缓存；缓存超过 N 天或未覆盖 today 时视为无效。"""
    try:
        raw = json.loads(CALENDAR_CACHE.read_text(encoding="utf-8"))
        fetched = date.fromisoformat(raw["fetched"])
        if (today - fetched).days > _CALENDAR_MAX_AGE_DAYS:
            return None
        days = {date.fromisoformat(s) for s in raw["dates"]}
        # 必须覆盖到今天（否则"今天不在集合里"会被误判成非交易日）
        if not days or max(days) < today:
            return None
        return days
    except Exception:
        return None


def _fetch_calendar(today: date) -> set[date] | None:
    """拉 akshare 交易日历并落缓存。失败返回 None（调用方决定怎么降级）。"""
    try:
        import akshare as ak

        df = ak.tool_trade_date_hist_sina()
        col = "trade_date"
        if col not in df.columns:
            return None
        days = {d.date() if hasattr(d, "date") else d for d in df[col]}
        # 只留今天前后各 3 年，避免缓存文件无谓变大
        days = {d for d in days if abs((d - today).days) <= 365 * 3}
        if not days:
            return None
        try:
            CALENDAR_CACHE.parent.mkdir(parents=True, exist_ok=True)
            CALENDAR_CACHE.write_text(json.dumps(
                {"fetched": today.isoformat(),
                 "dates": sorted(d.isoformat() for d in days)},
                ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass  # 缓存写不了不影响判定
        return days
    except Exception:
        return None


def is_trading_day(d: date, use_calendar: bool = True) -> bool | None:
    """True 交易日 / False 非交易日 / None 判不了。

    周末直接 False（不联网）。工作日查日历（缓存优先）；``--no-calendar`` 时
    退化为「工作日即交易日」（节假日会被当交易日 —— 但此时若 .day 陈旧，仍会
    等待后失败，只是多花等待时间，不会写坏数据）。
    """
    if d.weekday() >= 5:
        return False
    if not use_calendar:
        return True
    days = _load_calendar_cache(d) or _fetch_calendar(d)
    if days is None:
        return None
    return d in days


# ─────────────────────────── 判定（纯函数）───────────────────────────
def judge(expected: date, bars: dict[str, date | None],
          trading: bool | None) -> tuple[int, str]:
    """返回 (退出码, 原因)。

    * 取**最小**末根日期：任一指数落后即说明这包数据没下完（不信最大值）。
    * 三只指数全读不出来 → 致命（配置/目录错了，不是"数据没到"）。
    * ``trading is False`` → 今天不开市，无需新鲜数据。
    * ``trading is None`` → **判不了就失败**：宁可红灯，也不要放行一次
      可能只写了一半的同步（这正是 2026-10-23 的失败模式）。
    """
    got = {k: v for k, v in bars.items() if v is not None}
    if not got:
        return EXIT_FATAL, "三只指数的 .day 都读不出来（vipdoc 路径或文件异常）"
    worst = min(got.values())
    if worst >= expected:
        return EXIT_OK, "fresh"
    if trading is False:
        return EXIT_OK, "non-trading-day"
    if trading is None:
        return EXIT_STALE, "stale-and-calendar-unknown"
    return EXIT_STALE, "stale"


def skip_reason(now: datetime, expected: date) -> str | None:
    """按墙钟决定是否可以不做检查（返回原因，None 表示必须检查）。"""
    if expected != now.date():
        return None                      # 显式指定了别的日期（补跑/排查），照查
    if now.weekday() >= 5:
        return "周末"
    if now.time() < MARKET_CLOSE:
        return f"未收盘（{MARKET_CLOSE.strftime('%H:%M')} 前不检查今日）"
    return None


# ─────────────────────────── 主流程 ───────────────────────────
def run(vipdoc: Path | str | None = None, expected: date | None = None,
        wait_seconds: int = 1800, poll_seconds: int = 30,
        use_calendar: bool = True, now: datetime | None = None) -> int:
    now = now or datetime.now()
    expected = expected or now.date()
    root = Path(vipdoc) if vipdoc else Path(config.get_tdx_vipdoc_path())

    print(f"[tdx_freshness] vipdoc   = {root}")
    print(f"[tdx_freshness] expected = {expected}")

    if not root.exists():
        print(f"[tdx_freshness] FATAL: vipdoc 目录不存在: {root}")
        return EXIT_FATAL

    why_skip = skip_reason(now, expected)
    if why_skip:
        print(f"[tdx_freshness] SKIP: {why_skip}")
        return EXIT_OK

    trading = is_trading_day(expected, use_calendar=use_calendar)
    if trading is False:
        print(f"[tdx_freshness] SKIP: {expected} 非交易日（休市）")
        return EXIT_OK
    if trading is None:
        print("[tdx_freshness] WARN: 交易日历不可用，仅按 .day 末根判定")

    deadline = _time.monotonic() + max(0, wait_seconds)
    announced = False
    while True:
        bars = read_index_bars(root)
        detail = " | ".join(f"{k}={v}" for k, v in bars.items())
        rc, why = judge(expected, bars, trading)
        if rc == EXIT_OK:
            print(f"[tdx_freshness] OK: 末根 {detail}")
            return EXIT_OK
        if rc == EXIT_FATAL:
            print(f"[tdx_freshness] FATAL: {why}（{detail}）")
            return EXIT_FATAL

        left = deadline - _time.monotonic()
        if left <= 0:
            print(f"[tdx_freshness] STALE: 末根 {detail} < {expected}；"
                  f"已等满 {wait_seconds}s，通达信盘后数据仍未下完")
            print("[tdx_freshness] 处置：在通达信「盘后数据下载」完成后重跑 "
                  "sync_daily.bat（或稍等再跑）。本次不写库，避免写入不完整的一天。")
            return EXIT_STALE

        if not announced:
            print(f"[tdx_freshness] 末根 {detail} < {expected}；"
                  f"等待通达信下载（最长 {wait_seconds}s，每 {poll_seconds}s 重试）")
            announced = True
        _time.sleep(min(poll_seconds, left))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="上游 .day 新鲜度守卫")
    ap.add_argument("--vipdoc", default="", help="vipdoc 根目录（默认取 config）")
    ap.add_argument("--date", default="", help="期望日期 YYYY-MM-DD（默认今天）")
    ap.add_argument("--wait-seconds", type=int, default=1800,
                    help="有界等待秒数（0 = 立即判定；默认 1800s，与 preflight 对齐）")
    ap.add_argument("--poll-seconds", type=int, default=30)
    ap.add_argument("--no-calendar", action="store_true",
                    help="不联网查交易日历，按工作日近似")
    a = ap.parse_args(argv)

    expected = date.fromisoformat(a.date) if a.date else None
    return run(vipdoc=a.vipdoc or None, expected=expected,
               wait_seconds=a.wait_seconds, poll_seconds=a.poll_seconds,
               use_calendar=not a.no_calendar)


if __name__ == "__main__":
    sys.exit(main())
