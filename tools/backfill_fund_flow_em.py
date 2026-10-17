"""东财资金流回补工具 —— 回补最近 120 个交易日到独立表 ``fund_flow_daily_em``。

背景（为什么要这个工具）
------------------------
同一批「资金流」数据有两个源，口径不同：
  * **同花顺** ``ak.stock_fund_flow_individual`` —— 只有**当日横截面**，无历史、无 date 参数；
    是本项目**往后累积的主源**（列全、可续现有 ``fund_flow_daily``、口径统一）。
  * **东财** ``ak.stock_individual_fund_flow`` —— 唯一**按股取时间序列**的接口，
    但**硬上限 120 个交易日**（无日期参数、不能翻页）。仅用于初版 IC 的**一次性回补**。

🔴 两源对「主力」的定义不同，**严禁混源拼成一条序列**（用户已拍板「双源并行、物理隔离、
绝不拼接」）。因此本工具写入**独立表** ``fund_flow_daily_em``，任何下游**不得**与
``fund_flow_daily`` 合并。表 DDL 见 ``data/database.py::_ensure_tables``。

限流防护（本工具的重点）
------------------------
东财该接口的 host（``push2his.eastmoney.com``）在沙箱代理下曾被整段限流
（连打 20 次全 ``ProxyError``）。无法区分是东财反爬还是代理限流，因此本工具：
  * 每股带**重试 + 指数退避**（``--retries``，默认 3）；
  * 实现**连续失败熔断**：连续 ``--break-after``（默认 5）次失败即**停止**并报告已完成
    多少、建议稍后重跑——而不是硬跑 5200 次全部失败；
  * 具备**断点续跑**：已存在的 ``(symbol, trade_date)`` 跳过（纯幂等 upsert 之外的省钱优化）。

退出码
------
* ``0`` —— 全部成功（含「全部跳过，无需回补」）。
* ``2`` —— 参数或环境错误（如 ``--symbols`` 与 ``--limit`` 皆空、库不可写打开）。
* ``4`` —— 部分失败：有股票失败，但整体跑完且未触发熔断。
* ``5`` —— 触发熔断，提前停止。

用法
----
    python tools/backfill_fund_flow_em.py --limit 20               # 试跑前 20 只
    python tools/backfill_fund_flow_em.py --symbols 000001,600519  # 指定股票
    python tools/backfill_fund_flow_em.py --db copy.duckdb         # 指向副本库
    python tools/backfill_fund_flow_em.py --dry-run --limit 5      # 只取数不写库
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# ─────────────────────────── 退出码 ───────────────────────────
EXIT_OK = 0          # 全部成功
EXIT_ENV = 2         # 参数 / 环境错误
EXIT_PARTIAL = 4     # 部分失败（有股票失败但整体跑完）
EXIT_BREAKER = 5     # 触发熔断，提前停止

#: 东财接口返回的列（akshare 现网列名）→ 本表列名。
#: 净额单位是**元**。``-净占比`` 列不落库（本表只存净额）。
_EM_COLUMN_MAP = {
    "日期": "trade_date",
    "收盘价": "close",
    "涨跌幅": "pct_change",
    "主力净流入-净额": "main_net",
    "超大单净流入-净额": "xl_net",
    "大单净流入-净额": "l_net",
    "中单净流入-净额": "m_net",
    "小单净流入-净额": "s_net",
}

#: 落库列（与 DDL 一致；显式列名 INSERT，遵循本仓「一律显式列名」约定）。
_INSERT_COLS = ["symbol", "trade_date", "close", "pct_change",
                "main_net", "xl_net", "l_net", "m_net", "s_net"]


# ─────────────────────────── 纯函数（可单测的核心逻辑） ───────────────────────────

def normalize_em_frame(raw: pd.DataFrame, symbol: str) -> pd.DataFrame:
    """把东财原始 DataFrame 规整为落库形状（**纯函数**，不碰库）。

    :param raw: ``ak.stock_individual_fund_flow`` 返回的原始表。
    :param symbol: 6 位股票代码。
    :return: 含 :data:`_INSERT_COLS` 的 DataFrame（按 ``trade_date`` 升序）；
        缺列 / 空数据时返回空 DataFrame（调用方按「失败」处理）。
    """
    if raw is None or raw.empty:
        return pd.DataFrame(columns=_INSERT_COLS)
    df = raw.rename(columns=_EM_COLUMN_MAP)
    for col in _INSERT_COLS:
        if col not in df.columns and col != "symbol":
            df[col] = None
    df["symbol"] = str(symbol).strip().zfill(6)
    # 数值列强制转数值（东财偶尔返回带 '_' 或字符串），坏值 → NaN。
    for col in ["close", "pct_change", "main_net", "xl_net", "l_net", "m_net", "s_net"]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["trade_date"])
    # 输出列序固定为 _INSERT_COLS（与 DDL / 落库列一致），不受原始表列序影响。
    df = df[_INSERT_COLS].copy()
    return df.sort_values("trade_date").reset_index(drop=True)


def select_symbols(df: pd.DataFrame, symbols: str, limit: int) -> list[str]:
    """决定本次要回补的股票列表（**纯函数**）。

    :param df: 股票清单表，需含 ``symbol`` 列（或 ``code`` 列）。
    :param symbols: 逗号分隔的代码串；非空时**优先**用它（忽略 ``limit``）。
    :param limit: ``symbols`` 为空时，取前 ``limit`` 只；``0`` 表示全部。
    :return: 归一化后的 6 位代码列表。
    """
    if symbols.strip():
        return [s.strip().zfill(6) for s in symbols.split(",") if s.strip()]
    col = "symbol" if "symbol" in df.columns else "code"
    codes = [str(s).strip().zfill(6) for s in df[col].tolist()]
    return codes[:limit] if limit and limit > 0 else codes


def load_existing_keys(con, symbol: str) -> set[str]:
    """读某股在 ``fund_flow_daily_em`` 已有的 ``trade_date`` 集合（断点续跑用）。"""
    try:
        rows = con.execute(
            "SELECT trade_date FROM fund_flow_daily_em WHERE symbol = ?",
            [symbol]).fetchall()
    except Exception:  # noqa: BLE001 - 表不存在等 → 视为无已有数据
        return set()
    return {str(r[0]) for r in rows if r[0] is not None}


def filter_new_rows(df: pd.DataFrame, existing: set[str]) -> pd.DataFrame:
    """剔除 ``trade_date`` 已在库中的行（**纯函数**，断点续跑）。

    :param df: :func:`normalize_em_frame` 的输出。
    :param existing: 已存在的 ``trade_date`` 字符串集合（``'YYYY-MM-DD'``）。
    :return: 仅含新日期的行；若全已存在则为空表。
    """
    if df.empty:
        return df
    keys = df["trade_date"].astype(str).str.slice(0, 10)
    return df[~keys.isin(existing)].reset_index(drop=True)


def should_trip_breaker(consecutive_failures: int, threshold: int) -> bool:
    """判定是否应触发熔断（**纯函数**）。

    :param consecutive_failures: 当前连续失败次数。
    :param threshold: 触发阈值（``<=0`` 表示禁用熔断）。
    :return: ``True`` 表示应停止本轮回补。
    """
    if threshold <= 0:
        return False
    return consecutive_failures >= threshold


# ─────────────────────────── 取数（可注入） ───────────────────────────

def default_fetch(symbol: str):
    """默认取数函数：调 akshare 东财接口（**只在真正跑批时才 import akshare**）。

    ``ak.stock_individual_fund_flow`` 需要 ``stock`` 与 ``market`` 两个参数；
    市场由代码前缀推断：``6``→``sh``，``0``/``3``→``sz``，``4``/``8``→``bj``。

    :param symbol: 6 位股票代码。
    :return: 东财原始 DataFrame。
    """
    import akshare as ak

    code = str(symbol).strip().zfill(6)
    if code.startswith("6"):
        market = "sh"
    elif code.startswith(("4", "8")):
        market = "bj"
    else:
        market = "sz"
    return ak.stock_individual_fund_flow(stock=code, market=market)


def fetch_with_retry(fetch_fn, symbol: str, retries: int) -> tuple[pd.DataFrame | None, str]:
    """带指数退避的取数（**不写库**）。

    :param fetch_fn: 取数函数（默认 :func:`default_fetch`），测试时可注入假函数。
    :param symbol: 6 位股票代码。
    :param retries: 最大尝试次数（``>=1``）。
    :return: ``(df, "")`` 成功；``(None, errmsg)`` 失败（含最后一次异常文本）。
    """
    attempt = 0
    last_err = ""
    while attempt < max(1, retries):
        attempt += 1
        try:
            return fetch_fn(symbol), ""
        except Exception as e:  # noqa: BLE001 - 需把任意取数异常转成「本轮失败」计数
            last_err = f"{type(e).__name__}: {e}"
            if attempt < max(1, retries):
                time.sleep(min(2 ** (attempt - 1), 30))  # 1s,2s,4s,...封顶 30s
    return None, last_err


# ─────────────────────────── IO ───────────────────────────

def write_rows(con, df: pd.DataFrame) -> int:
    """把规整后的行写入 ``fund_flow_daily_em``（显式列名 INSERT OR REPLACE）。"""
    if df is None or df.empty:
        return 0
    cols = ", ".join(_INSERT_COLS)
    con.execute("BEGIN")
    try:
        con.execute(f"""
            INSERT OR REPLACE INTO fund_flow_daily_em ({cols})
            SELECT {cols} FROM df
        """)
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return len(df)


def _default_db() -> Path:
    """默认库路径（延迟导入 config，避免 import 期副作用）。"""
    try:
        import config
        return Path(config.DB_PATH)
    except Exception:  # noqa: BLE001 - 极端环境退化到约定路径
        return _ROOT / "data_cache" / "stock_system.duckdb"


def _reconfigure_stdout() -> None:
    """输出编码对齐：**交互终端跟随控制台代码页，重定向时才强制 UTF-8**。

    🔴 不能无条件改为 UTF-8：Windows ``cmd`` 默认代码页 936(GBK)，
    把 UTF-8 字节塞进 GBK 控制台会变成「鐩�鏍囧簱」这种乱码（2026-10-17 双击
    ``backfill_fund_flow_em.bat`` 实测）。仅在 stdout/stderr **不是终端**
    （管道 / 重定向 / 日志捕获）时才强制 UTF-8，保证写文件可读。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            is_tty = bool(getattr(stream, "isatty", lambda: False)())
            if not is_tty:
                stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def _fmt_secs(sec: float) -> str:
    """秒数 → 人读 ``'Xm Ys'``。"""
    m, s = divmod(int(sec), 60)
    return f"{m}m{s}s" if m else f"{s}s"


# ─────────────────────────── 编排 ───────────────────────────

def run_backfill(con, symbols: list[str], *, fetch_fn=default_fetch, retries: int = 3,
                 sleep: float = 1.0, dry_run: bool = False,
                 break_after: int = 5, progress_every: int = 100) -> dict:
    """对 ``symbols`` 逐个回补（**本函数的取数可注入，便于测试**）。

    :param con: 已打开的 DuckDB 连接（调用方负责建表与关闭）。
    :param symbols: 要回补的 6 位代码列表。
    :param fetch_fn: 取数函数（注入点）。
    :param retries: 每股最大尝试次数。
    :param sleep: 每股之间间隔秒数（``dry_run`` 下同样遵守）。
    :param dry_run: 只取数、规整，**不写库**。
    :param break_after: 连续失败熔断阈值（``<=0`` 禁用）。
    :param progress_every: 每处理多少只打印一行进度（``<=0`` 关闭）。
    :return: ``{done, skipped, failed, written_rows, tripped, failures:[(symbol,err)], retcode}``。
    """
    done = skipped = failed = written_rows = 0
    consecutive = 0
    tripped = False
    failures: list[tuple[str, str]] = []
    t0 = time.monotonic()
    total = len(symbols)

    for i, symbol in enumerate(symbols, start=1):
        existing = set() if dry_run else load_existing_keys(con, symbol)
        raw, err = fetch_with_retry(fetch_fn, symbol, retries)
        if raw is None:
            failed += 1
            consecutive += 1
            failures.append((symbol, err))
            print(f"  [FAIL] {symbol}: {err}")
            if should_trip_breaker(consecutive, break_after):
                tripped = True
                print(f"[breaker] 连续失败 {consecutive} 次（阈值 {break_after}）→ 提前停止。")
                print(f"[breaker] 已完成 {done} 只（跳过 {skipped}），失败 {failed} 只；"
                      f"建议稍后重跑本工具（断点续跑会自动跳过已入库部分）。")
                break
        else:
            consecutive = 0
            df = normalize_em_frame(raw, symbol)
            fresh = filter_new_rows(df, existing)
            if fresh.empty:
                skipped += 1
            elif dry_run:
                done += 1
                written_rows += len(fresh)
            else:
                n = write_rows(con, fresh)
                written_rows += n
                done += 1

        if progress_every and i % progress_every == 0:
            elapsed = time.monotonic() - t0
            rate = elapsed / i
            eta = rate * (total - i)
            print(f"[progress] {i}/{total}  已用 {_fmt_secs(elapsed)}  "
                  f"预计剩余 {_fmt_secs(eta)}  写入 {written_rows} 行  "
                  f"(ok={done} skip={skipped} fail={failed})")

        if sleep > 0 and i < total:
            time.sleep(sleep)

    if tripped:
        retcode = EXIT_BREAKER
    elif failed > 0:
        retcode = EXIT_PARTIAL
    else:
        retcode = EXIT_OK
    return {"done": done, "skipped": skipped, "failed": failed,
            "written_rows": written_rows, "tripped": tripped,
            "failures": failures, "retcode": retcode}


def _parse_args(argv):
    """解析命令行参数。"""
    ap = argparse.ArgumentParser(
        prog="backfill_fund_flow_em.py",
        description="东财资金流回补：最近 120 交易日 → 独立表 fund_flow_daily_em（与同花顺隔离）。",
    )
    ap.add_argument("--symbols", default="", help="逗号分隔的股票代码（优先于 --limit）")
    ap.add_argument("--limit", type=int, default=0,
                    help="只跑前 N 只（试跑建议 20）；全量请用 --all")
    ap.add_argument("--all", action="store_true",
                    help="全量回补（股票清单中的所有股票，约 5800 只 / 2~3 小时）")
    ap.add_argument("--db", default="", help="目标库路径（默认生产库；可指向副本）")
    ap.add_argument("--sleep", type=float, default=1.0, help="每股间隔秒数（默认 1.0，不得小于 1.0）")
    ap.add_argument("--retries", type=int, default=3, help="每股最大尝试次数（默认 3，指数退避）")
    ap.add_argument("--break-after", type=int, default=5,
                    help="连续失败熔断阈值（默认 5；<=0 禁用）")
    ap.add_argument("--dry-run", action="store_true", help="只取数不写库")
    return ap.parse_args(argv)


def _load_symbol_universe() -> pd.DataFrame:
    """读取股票清单（用于 ``--limit`` 模式）。优先 stock_info，退化到 daily_kline。"""
    from data.database import get_connection
    conn = get_connection(read_only=True)
    try:
        try:
            return conn.execute("SELECT symbol FROM stock_info ORDER BY symbol").df()
        except Exception:  # noqa: BLE001 - stock_info 不存在时退化
            return conn.execute(
                "SELECT DISTINCT symbol FROM daily_kline ORDER BY symbol").df()
    finally:
        conn.close()


def main(argv=None) -> int:
    """CLI 入口：返回 ``0`` / ``2`` / ``4`` / ``5``。"""
    args = _parse_args(argv)
    _reconfigure_stdout()

    if args.sleep < 1.0 and not args.dry_run:
        print("[err] --sleep 不得小于 1.0（东财限流防护）。", file=sys.stderr)
        return EXIT_ENV
    if args.all and (args.symbols.strip() or args.limit > 0):
        # 显式互斥：--all 与 --limit/--symbols 同时给会产生「到底跑几只」的歧义，
        # 宁可报错也不要静默按其中一个执行。
        print("[err] --all 不能与 --symbols / --limit 同时使用。", file=sys.stderr)
        return EXIT_ENV
    if not args.symbols.strip() and args.limit <= 0 and not args.all:
        # 🔴 --limit 0 不等于「全量」：必须显式 --all。否则「忘了带参数」会直接
        #    跑 2~3 小时全量（本检查就是防这个）。旧文档写的 `--limit 0` 是错的。
        print("[err] 必须给出 --symbols / --limit N / --all"
              "（试跑用 --limit 20；全量用 --all）。", file=sys.stderr)
        return EXIT_ENV

    import duckdb
    from data.database import _ensure_tables

    db_path = Path(args.db) if args.db else _default_db()
    if not db_path.exists():
        print(f"[err] 数据库不存在：{db_path}", file=sys.stderr)
        return EXIT_ENV

    if args.symbols.strip():
        symbols = select_symbols(pd.DataFrame(), args.symbols, args.limit)
    else:
        try:
            universe = _load_symbol_universe()
        except Exception as e:  # noqa: BLE001 - 库被独占 / 读失败 → 环境错误
            print(f"[err] 读取股票清单失败：{e}", file=sys.stderr)
            return EXIT_ENV
        # --all 与 --limit 已互斥 ⇒ 此处 args.limit 必为 0，而 select_symbols 的
        # 「limit=0 表示全部」正好就是 --all 的语义。
        symbols = select_symbols(universe, "", args.limit)

    if not symbols:
        print("[err] 股票列表为空。", file=sys.stderr)
        return EXIT_ENV

    print(f"[backfill] 目标库: {db_path}")
    print(f"[backfill] 股票数: {len(symbols)}  sleep={args.sleep}s  retries={args.retries}  "
          f"break_after={args.break_after}{'  [DRY-RUN]' if args.dry_run else ''}")

    con = duckdb.connect(str(db_path), read_only=False)
    try:
        if not args.dry_run:
            _ensure_tables(con)
        result = run_backfill(con, symbols, retries=args.retries, sleep=args.sleep,
                              dry_run=args.dry_run, break_after=args.break_after)
    finally:
        con.close()

    print(f"[backfill] 完成：新增 {result['done']} 只，跳过 {result['skipped']} 只，"
          f"失败 {result['failed']} 只，写入 {result['written_rows']} 行。"
          f"退出码 {result['retcode']}。")
    return result["retcode"]


if __name__ == "__main__":
    raise SystemExit(main())
