"""日线成交额（amount）幂等回填工具 —— 用本地 TDX ``.day`` 补 ``daily_kline`` 的 NULL 成交额。

背景（为什么要这个工具）
------------------------
``data/sync.py::_fetch_latest_from_akshare`` 旧版把 akshare 返回的 DataFrame
**硬编码裁成 OHLCV 5 列**，丢掉了 ``amount``（成交额/元）；再经
``data/database.py::insert_kline*`` 的「df 无 amount 列 → 写 None」兜底，使
**所有 source='akshare' 的行 amount 恒为 NULL**。2026-10-10 实测污染
``2026-09-15~09-18 / 09-28`` 共 **20,717 行**，占 daily_kline 全表 NULL 的 100%。

根因已在 ``data/sync.py`` 修复（新增 ``_KLINE_SOURCE_COLS`` 上游列契约，含 amount），
但**已污染的历史行**需要本工具回填。

为什么可以直接用 ``.day`` 的原始 amount 覆盖
-----------------------------------------
``amount`` 是**复权不变量**（成交额守恒）：``tools/build_adj_factor.py`` 与
``tools/materialize_qfq.py`` 都注明「amount 不变」。所以 ``.day`` 的原始成交额
可直接写入 daily_kline，**无需任何复权换算**，也不会与 qfq 价口不一致
（抽样逐位比对已确认：DB 的 amount 与 TDX ``.day`` 的 amount 完全相等）。

🔴 本工具只更新 ``amount IS NULL`` 的行，**绝不改动**
``open/high/low/close/volume/source/updated_at``。

退出码
------
* ``0`` —— 成功（含「无需回填 / 全部跳过」；``--dry-run`` 且 unresolved 为空）。
* ``4`` —— 仍有 NULL：``--check`` 命中仍有 NULL（回填未完成）、``--dry-run`` 存在
  unresolved（无法从 .day 取到值）、或真跑后仍存在无法解释的 NULL。
* ``2`` —— 自身失败（参数/环境错误；或写后自检 + trim() 全扫补做后仍对不上）。

用法
----
    python tools/backfill_kline_amount.py --dry-run         # 只报告将更新多少行（不写库；unresolved 非空→4）
    python tools/backfill_kline_amount.py --check           # 只读报告全表 NULL（有 NULL→退出码 4）
    python tools/backfill_kline_amount.py                   # 真跑（写库！）
    python tools/backfill_kline_amount.py --db copy.duckdb  # 指向副本库
    python tools/backfill_kline_amount.py --undo undo.json  # 按登记键把 amount 置回 NULL（回滚）

回归守卫在 ``tests/``：``test_backfill_kline_amount.py``（纯逻辑 + 端到端）与
``test_daily_kline_amount_complete.py``（活库守卫）。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date, datetime
from pathlib import Path

import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

EXIT_OK = 0       # 成功
EXIT_FAIL = 2     # 自身失败（参数/环境错误；补做后仍对不上）
EXIT_NULLS = 4    # 仍有 NULL（含 --check 命中 / 真跑后仍有无法解释的 NULL）


# ─────────────────────────── 纯逻辑（可单测：不碰 DuckDB / 文件系统） ───────────────────────────

def _as_date(v) -> date:
    """把 ``date`` / ``datetime`` / 时间戳样值统一成 ``datetime.date``。"""
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return pd.Timestamp(v).date()


def group_null_keys(rows) -> dict[str, list[date]]:
    """把 ``[(symbol, trade_date), ...]`` 按 symbol 分组（日期升序去重）。

    **纯函数**，不碰 DuckDB / 文件系统，便于单测。

    :param rows: ``conn.execute("SELECT DISTINCT symbol, trade_date ...")`` 的行序列。
    :return: ``{symbol: [trade_date, ...]}``（每个 symbol 的日期已排序去重）。
    """
    out: dict[str, list[date]] = {}
    for symbol, trade_date in rows:
        sym = str(symbol).strip()
        out.setdefault(sym, []).append(_as_date(trade_date))
    for sym in out:
        out[sym] = sorted(set(out[sym]))
    return out


def build_updates(symbol: str, needed_dates, day_df) -> tuple[list[tuple], list[date]]:
    """对单只股票，从 ``.day`` 数据里为缺失日期取 amount。

    **纯函数**（不碰 DuckDB / 文件系统）。

    :param symbol: 6 位股票代码。
    :param needed_dates: 需要回填的日期列表（``datetime.date``）。
    :param day_df: ``data.tdx_reader.parse_day_file`` 的输出（``DatetimeIndex`` 为
        ``trade_date``，列含 ``amount``），或 ``None``。
    :return: ``(updates, unresolved)``：
        * ``updates``: ``[(symbol, trade_date, amount_float), ...]``，**仅**含 amount
          有效（非 NaN/None 且 ``> 0``）的日期。
        * ``unresolved``: ``[trade_date, ...]`` —— ``.day`` 里找不到该日，或该日
          amount 为 NaN/None/``<= 0`` 的日期（**不得猜测**）。
    """
    sym = str(symbol).strip()
    needed = [_as_date(d) for d in needed_dates]

    # 上游整体缺失（无文件 / 空文件 / 无 amount 列）→ 全部 unresolved。
    if day_df is None or len(day_df) == 0 or "amount" not in getattr(day_df, "columns", []):
        return [], list(needed)

    # 建 date -> amount 映射
    amounts: dict[date, object] = {}
    for idx, val in day_df["amount"].items():
        d = idx.date() if hasattr(idx, "date") else _as_date(idx)
        amounts[d] = val

    updates: list[tuple] = []
    unresolved: list[date] = []
    for d in needed:
        val = amounts.get(d)
        if val is None:
            unresolved.append(d)          # .day 里没有该交易日
            continue
        try:
            f = float(val)
        except (TypeError, ValueError):
            unresolved.append(d)          # 非数值
            continue
        if f != f or f <= 0:              # NaN 或 <= 0
            unresolved.append(d)
            continue
        updates.append((sym, d, f))
    return updates, unresolved


# ─────────────────────────── 取数（可注入） ───────────────────────────

def default_day_reader(vipdoc_root):
    """返回一个 ``symbol -> DataFrame|None`` 的本地 TDX 读取器（**只在真正跑批时才 import**）。

    🔴 必须走 ``resolve_day_file``（市场感知）：曾按 ("sh","sz","bj") 顺序取第一个
    存在的文件，把上证指数点位写进个股 K 线（污染 4 只）。``resolve_day_file``
    返回 ``(market, path)`` 元组，注意解包；无匹配 → ``None``。
    """
    from data.tdx_reader import parse_day_file, resolve_day_file

    root = Path(vipdoc_root)

    def _read(symbol: str):
        resolved = resolve_day_file(root, symbol)
        if resolved is None:
            return None
        _market, path = resolved          # 返回 (market, path) 元组
        return parse_day_file(path)

    return _read


# ─────────────────────────── IO / 写库 ───────────────────────────

def fetch_null_rows(conn, source: str | None = None) -> list[tuple]:
    """读 ``amount IS NULL`` 的 ``(symbol, trade_date)`` 去重行（可选 source 过滤）。"""
    sql = "SELECT DISTINCT symbol, trade_date FROM daily_kline WHERE amount IS NULL"
    params: list = []
    if source:
        sql += " AND source = ?"
        params.append(source)
    sql += " ORDER BY symbol, trade_date"
    return conn.execute(sql, params).fetchall() if params else conn.execute(sql).fetchall()


def count_nulls(conn, source: str | None = None) -> int:
    """数全表 ``amount IS NULL`` 行数（可选 source 过滤）。"""
    sql = "SELECT count(*) FROM daily_kline WHERE amount IS NULL"
    params: list = []
    if source:
        sql += " AND source = ?"
        params.append(source)
    row = conn.execute(sql, params).fetchone() if params else conn.execute(sql).fetchone()
    return int(row[0]) if row else 0


def write_updates(conn, rows) -> int:
    """用 TEMP TABLE + UPDATE FROM 批量写 amount（只改 amount，不整库重写）。

    :param rows: ``[(symbol, trade_date, amount_float), ...]``。
    """
    if not rows:
        return 0
    conn.execute("CREATE OR REPLACE TEMP TABLE _amt_fix "
                 "(symbol VARCHAR, trade_date DATE, amount DOUBLE)")
    conn.executemany("INSERT INTO _amt_fix VALUES (?, ?, ?)", rows)
    conn.execute("UPDATE daily_kline SET amount = f.amount FROM _amt_fix f "
                 "WHERE daily_kline.symbol = f.symbol AND daily_kline.trade_date = f.trade_date")
    return len(rows)


def rewrite_one_by_one(conn, rows) -> int:
    """对「本应有值却仍为 NULL」的键，用 ``trim()`` 全扫形式逐条补做。

    🔴 项目铁律：本库 daily_kline 的 zone-map 已过期，等值查可能**静默丢行**；
    ``trim(symbol) = ?`` 强制全扫（``tools/refresh_qfq.py`` 同法）。
    """
    n = 0
    for sym, d, amt in rows:
        conn.execute("UPDATE daily_kline SET amount = ? "
                     "WHERE trim(symbol) = ? AND trade_date = ?",
                     [amt, str(sym).strip(), d])
        n += 1
    return n


def _default_undo_path() -> Path:
    """默认 undo 文件：``data_cache/amt_backfill_undo_<YYYYmmdd_HHMMSS>.json``。"""
    from config import DATA_DIR
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    return Path(DATA_DIR) / f"amt_backfill_undo_{ts}.json"


def _write_undo(undo_path, updates) -> Path:
    """把本次改动的 ``(symbol, trade_date)`` 键清单写到 JSON，返回落盘路径。"""
    p = Path(undo_path) if undo_path else _default_undo_path()
    payload = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "count": len(updates),
        "keys": [[str(s).strip(), _as_date(d).isoformat()] for s, d, _a in updates],
    }
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def undo_from_file(conn, path) -> int:
    """按 undo 文件登记的键，把 amount 置回 NULL。返回处理键数。

    🔴 批量 + 单事务：20,717 键逐条 UPDATE 实测 ~293s，且无事务 → 中断会留下
    「半回滚」状态（副本上实测踩到 NULL=8490 的中间态）。现改为
    TEMP TABLE + ``UPDATE ... FROM`` 批量置 NULL，并在**同一事务内**自检 + trim()
    全扫兜底 —— 要么全回滚、要么不回滚，绝不半途。

    undo 文件里的 ``trade_date`` 是 ``YYYY-MM-DD`` 字符串：先在 Python 侧转成
    ``datetime.date`` 再写进 DATE 列（避免依赖 VARCHAR→DATE 的隐式转换）。
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    keys = data.get("keys", [])
    if not keys:
        return 0
    # 显式转 date（undo JSON 存的是 ISO 字符串），避免 VARCHAR→DATE 隐式转换歧义
    norm = [(str(s).strip(), _as_date(iso)) for s, iso in keys]

    conn.execute("BEGIN")
    try:
        conn.execute("CREATE OR REPLACE TEMP TABLE _amt_undo "
                     "(symbol VARCHAR, trade_date DATE)")
        conn.executemany("INSERT INTO _amt_undo VALUES (?, ?)", norm)
        conn.execute("UPDATE daily_kline SET amount = NULL FROM _amt_undo u "
                     "WHERE daily_kline.symbol = u.symbol "
                     "AND daily_kline.trade_date = u.trade_date")

        # 自检：本应被置 NULL 却仍非 NULL 的键（用 trim() 全扫命中带空格 symbol）
        still = conn.execute(
            "SELECT u.symbol, u.trade_date FROM _amt_undo u "
            "JOIN daily_kline d ON trim(d.symbol) = u.symbol "
            "AND d.trade_date = u.trade_date WHERE d.amount IS NOT NULL").fetchall()
        for s, d in still:
            conn.execute("UPDATE daily_kline SET amount = NULL "
                         "WHERE trim(symbol) = ? AND trade_date = ?",
                         [str(s).strip(), d])
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return len(norm)


# ─────────────────────────── 编排 ───────────────────────────

def backfill(conn, day_reader, *, dry_run: bool = False, source: str | None = None,
             undo_path=None, progress_every: int = 500) -> dict:
    """对全表 ``amount IS NULL`` 的行做一次回填（``day_reader`` 可取数注入，便于测试）。

    :param conn: 已打开的 DuckDB 连接（调用方负责生命周期）。
    :param day_reader: ``symbol -> DataFrame|None`` 的本地 .day 读取器。
    :param dry_run: 只报告、不写库、不写 undo。
    :param source: 只回填该 source（默认全部）。
    :param undo_path: undo 文件路径（默认自动生成在 data_cache/）。
    :return: 统计 dict（含 ``retcode``）。
    """
    t0 = time.monotonic()
    null_rows = fetch_null_rows(conn, source)
    by_sym = group_null_keys(null_rows)
    symbols = sorted(by_sym)

    all_updates: list[tuple] = []
    unresolved: list[tuple] = []          # (symbol, date)
    for i, sym in enumerate(symbols, start=1):
        try:
            day_df = day_reader(sym)
        except Exception as exc:  # noqa: BLE001 - 读取失败按 unresolved 处理，不猜测
            print(f"  [read-fail] {sym}: {type(exc).__name__}: {exc}")
            day_df = None
        ups, un = build_updates(sym, by_sym[sym], day_df)
        all_updates.extend(ups)
        unresolved.extend((sym, d) for d in un)
        if progress_every and i % progress_every == 0:
            print(f"[progress] 已处理 {i}/{len(symbols)} 只；累计计划更新 {len(all_updates)} 行")

    by_date: dict[str, int] = {}
    for _s, d, _a in all_updates:
        key = _as_date(d).isoformat()
        by_date[key] = by_date.get(key, 0) + 1

    result = {
        "db_nulls_before": len(null_rows),
        "symbols": len(symbols),
        "planned_rows": len(all_updates),
        "by_date": dict(sorted(by_date.items())),
        "unresolved": [(s, _as_date(d).isoformat()) for s, d in unresolved],
        "updated_rows": 0,
        "db_nulls_after": None,
        "undo_path": None,
        "retcode": EXIT_OK,
        "dry_run": dry_run,
        "seconds": time.monotonic() - t0,
    }

    if dry_run:
        # 🔴 --dry-run 退出码语义与 --check 对齐：存在 unresolved（无法从 .day 取到值）
        #    即视作「仍有 NULL 无法补齐」→ 4；全部可解析 → 0。
        result["retcode"] = EXIT_NULLS if unresolved else EXIT_OK
        return result

    # ── 真跑：写 amount ──
    write_updates(conn, all_updates)
    result["updated_rows"] = len(all_updates)
    result["undo_path"] = str(_write_undo(undo_path, all_updates))

    # ── 写后自检（必须）──
    null_after = count_nulls(conn, source)
    result["db_nulls_after"] = null_after
    if null_after > 0:
        remaining = {(str(s).strip(), _as_date(d)) for s, d in fetch_null_rows(conn, source)}
        still = [row for row in all_updates
                 if (str(row[0]).strip(), _as_date(row[1])) in remaining]
        if still:
            print(f"[selfcheck] 批量写后有 {len(still)} 个「本应有值」的键仍为 NULL，"
                  f"改用 trim() 全扫逐条补做 ...")
            rewrite_one_by_one(conn, still)
            null_after = count_nulls(conn, source)
            result["db_nulls_after"] = null_after

        # 补做后仍对不上 → 退出码 2 + 打印差异明细
        remaining2 = {(str(s).strip(), _as_date(d)) for s, d in fetch_null_rows(conn, source)}
        still2 = [(str(s).strip(), _as_date(d).isoformat()) for (s, d, _a) in all_updates
                  if (str(s).strip(), _as_date(d)) in remaining2]
        if still2:
            print(f"[selfcheck][FAIL] 补做后仍有 {len(still2)} 个本应更新的键为 NULL："
                  f"{still2[:20]}")
            result["retcode"] = EXIT_FAIL
            return result

    # 成功写完；若仍残留 NULL（如 unresolved 无法取到）→ 退出码 4
    result["retcode"] = EXIT_OK if (result["db_nulls_after"] or 0) == 0 else EXIT_NULLS
    return result


# ─────────────────────────── 报告 / CLI ───────────────────────────

def _print_result(result: dict) -> None:
    """人类可读地打印 backfill 结果。"""
    tag = "[dry-run]" if result["dry_run"] else "[backfill]"
    print(f"{tag} 回填前 amount IS NULL: {result['db_nulls_before']} 行，"
          f"涉及 {result['symbols']} 只股票")
    print(f"{tag} 计划更新: {result['planned_rows']} 行")
    if result["by_date"]:
        print(f"{tag} 按日分布:")
        for d, n in result["by_date"].items():
            print(f"    {d}: {n}")
    un = result["unresolved"]
    print(f"{tag} unresolved: {len(un)} 个（.day 无该日 / amount 无效，明细最多 50 条）")
    for s, d in un[:50]:
        print(f"    [unresolved] {s} {d}")
    if result["dry_run"]:
        print(f"{tag} 未写库。退出码 {result['retcode']}"
              f"（unresolved 非空 → 4，否则 0）。")
        return
    print(f"{tag} 实际写入 amount: {result['updated_rows']} 行")
    print(f"{tag} 回填后 amount IS NULL: {result['db_nulls_after']} 行")
    print(f"{tag} undo 文件: {result['undo_path']}")
    print(f"{tag} 耗时 {result['seconds']:.1f}s，退出码 {result['retcode']}")


def _reconfigure_stdout() -> None:
    """把 stdout/stderr 强制为 UTF-8（本机代码页非 UTF-8，中文否则乱码）。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def apply_db_override(db_path: str | None) -> None:
    """在**首次连接之前**把 ``data.database.DB_PATH`` 覆盖为 ``--db`` 指定的库。

    照抄 ``tools/check_db_integrity.py:413-417`` / ``tools/sync_market_extras.py``：
    ``get_connection()`` 是进程级单例且引用模块全局 ``DB_PATH`` → 先改全局再连接即生效。
    """
    if not db_path:
        return
    import data.database as dbmod
    p = Path(db_path)
    if not p.exists():
        raise ValueError(f"--db 指定的数据库不存在: {p}")
    dbmod.DB_PATH = p
    assert str(dbmod.DB_PATH) == str(p), "DB_PATH 覆盖失败"


def _vipdoc_root() -> Path:
    """通达信 vipdoc 根目录（config 自动探测）。"""
    import config
    r = config.get_tdx_vipdoc_path()
    if r is None:
        raise RuntimeError("未找到通达信 vipdoc 目录（config.get_tdx_vipdoc_path() 返回 None）")
    return Path(r)


def _parse_args(argv):
    ap = argparse.ArgumentParser(
        prog="backfill_kline_amount.py",
        description="用本地 TDX .day 回填 daily_kline 中 amount IS NULL 的行（幂等；只改 amount）。",
    )
    ap.add_argument("--dry-run", action="store_true",
                    help="只报告将更新多少行，不写库（unresolved 非空 → 退出码 4）")
    ap.add_argument("--check", action="store_true",
                    help="只读报告全表 amount IS NULL（有 NULL → 退出码 4）")
    ap.add_argument("--db", default="", help="目标库路径（默认生产库；可指向副本）")
    ap.add_argument("--undo", default="", help="按该 undo 文件把 amount 置回 NULL（回滚）")
    ap.add_argument("--source", default="", help="只回填该 source（默认全部，仅按 amount IS NULL）")
    return ap.parse_args(argv)


def main(argv=None) -> int:
    """CLI 入口：返回 ``0`` / ``2`` / ``4``。"""
    args = _parse_args(argv)
    _reconfigure_stdout()
    source = args.source.strip() or None

    # --undo：把登记的键置回 NULL（写库，走 get_connection）
    if args.undo:
        if not Path(args.undo).exists():
            print(f"[err] undo 文件不存在：{args.undo}", file=sys.stderr)
            return EXIT_FAIL
        apply_db_override(args.db)
        from data.database import get_connection
        conn = get_connection()
        n = undo_from_file(conn, args.undo)
        print(f"[undo] 已将 {n} 个键的 amount 置回 NULL（文件 {args.undo}）")
        return EXIT_OK

    apply_db_override(args.db)
    import duckdb
    import data.database as dbmod
    db_path = dbmod.DB_PATH
    print(f"[db] 目标库: {db_path}")

    # --check：只读报告全表 NULL（按 trade_date + source 分组）
    # 🔴 只读打开（read_only=True）以保证**绝不触碰生产库数据文件**。
    if args.check:
        con = duckdb.connect(str(db_path), read_only=True)
        try:
            total = count_nulls(con, source)
            sql = ("SELECT trade_date, source, count(*) n FROM daily_kline "
                   "WHERE amount IS NULL")
            params: list = []
            if source:
                sql += " AND source = ?"
                params.append(source)
            sql += " GROUP BY trade_date, source ORDER BY trade_date, source"
            rows = (con.execute(sql, params).fetchall() if params
                    else con.execute(sql).fetchall())
        finally:
            con.close()
        print(f"[check] amount IS NULL: {total} 行")
        for d, src, n in rows:
            print(f"    {d}  {src}  {n}")
        return EXIT_OK if total == 0 else EXIT_NULLS

    # --dry-run：也只读打开（不写库、不写 undo）
    if args.dry_run:
        reader = default_day_reader(_vipdoc_root())
        con = duckdb.connect(str(db_path), read_only=True)
        try:
            result = backfill(con, reader, dry_run=True, source=source)
        finally:
            con.close()
        _print_result(result)
        return result["retcode"]

    # 默认：真跑 —— 写库走 get_connection()（应用单例连接，勿绕过）。
    # ⚠️ 2026-11-24 起 get_connection 已**不再**设置 disabled_optimizers='filter_pushdown'
    #    （止血开关已移除，实测 A/B 丢行 0/400 且开关拖慢 3.3 倍）；此处注释随之更新。
    reader = default_day_reader(_vipdoc_root())
    from data.database import get_connection
    conn = get_connection()
    result = backfill(conn, reader, dry_run=False, source=source)
    _print_result(result)
    return result["retcode"]


if __name__ == "__main__":
    raise SystemExit(main())
