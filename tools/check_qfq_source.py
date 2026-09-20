"""数据源一致性哨兵：校验 daily_kline 与 TDX .day 本源是否一致（**只读**）。

背景（2026-09-19 真实事故）
--------------------------
`refresh_qfq.py::refresh_symbols` 曾按 `("sh","sz","bj")` 顺序取**第一个存在的**
.day 文件。sh 目录下的 `000xxx` 是**上证指数系列**，与深市主板个股代码完全同形：

    000009 → sh000009 指数 6900.72   （应为 sz000009 中国宝安 7.00）
    000681 → sh000681 指数 1875.47   （应为 sz000681 视觉中国 16.32）
    000682 → sh000682 指数 2685.10   （应为 sz000682 东方电子 10.72）
    000905 → sh000905 指数 7799.61   （应为 sz000905 厦门港务 9.40）

后果：指数点位被写进个股 K 线（污染数千行），且 000681 的 adjust_factor 被
DELETE 后只 INSERT 53 行 → 丢失 1,193 行。本源判定错误是「静默」的 —— 数据看起来
完整、价格看起来"像样"，只有做对照才能发现，所以需要常驻哨兵。

两条不变量
----------
A（锚点相等）：设 `L = min(DB max(trade_date), 本源 max date)`。
    因 `qfq[d] = raw[d] × adj[d] / adj[L]`，在锚点 L 上 factor=1 →
    **DB 在 L 日的 close 必须等于本源 close**（容差 max(0.005 元, 0.1%)）。
    错源会表现为比值 100~1000 倍，极易识别。

B（行数相等）：`COUNT(*) FROM daily_kline WHERE trim(symbol)=?` 必须等于本源
    `.day` 的**有效记录数**。指数侧历史含个股停牌日 → 错源会让行数偏多
    （000905 多 5 行）。

用法
----
    python tools/check_qfq_source.py                  # 全库逐只
    python tools/check_qfq_source.py --symbols 000905,000681
    python tools/check_qfq_source.py --json           # 机器可读
    python tools/check_qfq_source.py --db p.duckdb --vipdoc D:\\vipdoc   # 体检副本

退出码
------
    0  干净（无违规）
    2  发现违规（便于接调度 / CI）
    1  运行异常（vipdoc 缺失、库打不开等）

只读保证：全程 `read_only=True`，只做 SELECT；**绝不写库**。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

DEFAULT_VIPDOC = r"C:\zd_zxzq_gm\vipdoc"
# 锚点容差：绝对 0.005 元 或 相对 0.1%，取宽者（前复权四舍五入/浮点误差）
ANCHOR_ABS_TOL = 0.005
ANCHOR_REL_TOL = 0.001
# 打开只读连接的重试上限（库被别的写进程独占时退避）
OPEN_ATTEMPTS = 15
OPEN_DELAY = 2.0
_MAX_LIST = 40


def _open_readonly(db_path, attempts: int = OPEN_ATTEMPTS, delay: float = OPEN_DELAY):
    """以只读方式打开库；被写进程独占时退避重试（不硬失败）。

    自建连接**必须**禁用 filter_pushdown，否则等值查会静默丢行（老账），
    会假报「缺数据」。
    """
    import duckdb

    last = None
    for i in range(max(1, attempts)):
        try:
            con = duckdb.connect(str(db_path), read_only=True)
        except Exception as e:  # 库被独占 / 文件忙 → 退避
            last = e
            if i < attempts - 1:
                time.sleep(delay)
            continue
        try:
            con.execute("SET disabled_optimizers='filter_pushdown'")
        except Exception:
            pass
        return con
    raise RuntimeError(f"只读打开 {db_path} 失败（已重试 {attempts} 次）：{last}")


def _db_snapshot(con) -> tuple[list, dict]:
    """一次扫描取「每只股票的 行数 / 最新日 / 最新日收盘价」。

    用窗口函数一次完成 —— 绝不要对 5,232 只逐只跑 `trim(symbol)=?` 聚合
    （trim 用不上 zone-map，那是 5,232 次全表扫描）。
    """
    query = """
    WITH k AS (
      SELECT trim(symbol) AS symbol, trade_date, close,
             count(*)     OVER (PARTITION BY trim(symbol)) AS n,
             row_number() OVER (PARTITION BY trim(symbol)
                                ORDER BY trade_date DESC) AS rn
      FROM daily_kline
    )
    SELECT symbol, trade_date, close, n FROM k WHERE rn = 1 ORDER BY symbol
    """
    rows = con.execute(query).fetchall()
    meta = {}
    ordered = []
    for symbol, last_date, last_close, n in rows:
        sym = str(symbol).strip().zfill(6)
        ordered.append(sym)
        meta[sym] = {
            "n": int(n),
            "db_max": last_date,
            "db_close_at_max": None if last_close is None else float(last_close),
        }
    return ordered, meta


def _db_close_at(con, symbol: str, day) -> float | None:
    """取 DB 中该股在指定交易日的 close（仅 DB 领先于本源时才需要）。"""
    r = con.execute(
        "SELECT close FROM daily_kline "
        "WHERE trim(symbol) = ? AND trade_date = ?", [symbol, day]).fetchone()
    return float(r[0]) if r and r[0] is not None else None


def _close_series_by_date(src) -> dict:
    """本源的 {date: close}（parse_day_file 的索引是 DatetimeIndex）。"""
    return {d.date(): float(c) for d, c in zip(src.index, src["close"])}


def run_check(db_path, vipdoc_root, symbols: list[str] | None, limit: int = 0,
              progress: bool = True) -> dict:
    """执行全量（或指定）校验，返回结果 dict。异常向上抛（CLI 转 exit 1）。"""
    from data.tdx_reader import parse_day_file, resolve_day_file

    vipdoc = Path(vipdoc_root)
    if not vipdoc.exists():
        raise RuntimeError(f"vipdoc 目录不存在：{vipdoc}")

    result = {
        "ok": True,
        "checked": 0,
        "skipped_no_source": 0,
        "errors": 0,
        "violations": [],
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "vipdoc": str(vipdoc),
        "db": str(db_path),
    }
    # 指定 --symbols 时额外回填逐只明细（便于修复后取证）；全量跑则保持精简
    details: list[dict] = []
    want_details = bool(symbols)

    con = _open_readonly(db_path)
    try:
        ordered, meta = _db_snapshot(con)
        universe = [s.zfill(6) for s in symbols] if symbols else ordered
        if limit and limit > 0:
            universe = universe[:limit]

        t0 = time.time()
        for i, sym in enumerate(universe, 1):
            m = meta.get(sym)
            if m is None:
                # 指定的代码不在库中
                result["skipped_no_source"] += 1
                continue

            resolved = resolve_day_file(vipdoc, sym)
            if resolved is None:
                result["skipped_no_source"] += 1
                continue
            market, path = resolved

            try:
                src = parse_day_file(path)
            except Exception:
                result["errors"] += 1
                continue
            if src is None or src.empty:
                result["skipped_no_source"] += 1
                continue

            close_by_date = _close_series_by_date(src)
            src_n = len(close_by_date)
            src_max = max(close_by_date)
            db_max = m["db_max"]

            # L = min(DB 最大日, 本源最大日)
            L = db_max if db_max <= src_max else src_max
            src_close = close_by_date.get(L)
            if src_close is None:
                # L 不是本源交易日（DB 有本源没有的日期）→ 这类由不变量 B 兜底
                db_close = None
            elif L == db_max:
                db_close = m["db_close_at_max"]
            else:  # DB 领先于本源：L=src_max，需单独查
                db_close = _db_close_at(con, sym, L)

            kinds = []
            tol = max(ANCHOR_ABS_TOL, ANCHOR_REL_TOL * abs(src_close or 0.0))
            if (src_close is not None and db_close is not None
                    and abs(db_close - src_close) > tol):
                kinds.append("anchor")
            if m["n"] != src_n:
                kinds.append("rows")

            result["checked"] += 1
            if want_details:
                details.append({
                    "symbol": sym, "market": market, "anchor_date": str(L),
                    "db_close": db_close, "src_close": src_close,
                    "db_rows": m["n"], "src_rows": src_n,
                    "violations": kinds,
                })
            if kinds:
                result["violations"].append({
                    "symbol": sym,
                    "market": market,
                    "path": str(path),
                    "kinds": kinds,
                    "anchor_date": str(L),
                    "db_close": db_close,
                    "src_close": src_close,
                    "ratio": (round(db_close / src_close, 3)
                              if (db_close is not None and src_close) else None),
                    "db_rows": m["n"],
                    "src_rows": src_n,
                })

            if progress and i % 500 == 0:
                print(f"  … 已比对 {i:,}/{len(universe):,}  "
                      f"（违规 {len(result['violations'])}）", flush=True)

        if progress:
            print(f"  比对完成，耗时 {time.time() - t0:.0f}s", flush=True)
    finally:
        con.close()

    # 违规按「比值偏离 / 行数差」降序，方便看最严重的
    result["violations"].sort(
        key=lambda v: (abs((v["ratio"] or 1.0) - 1.0), abs(v["db_rows"] - v["src_rows"])),
        reverse=True)
    result["ok"] = not result["violations"]
    result["details"] = details
    return result


def _print_summary(r: dict) -> None:
    """打印人类可读摘要。"""
    print("=== 数据源一致性哨兵（DB 锚点/行数 vs TDX 本源）===")
    print(f"  检查时间   : {r['checked_at']}")
    print(f"  库         : {r['db']}")
    print(f"  vipdoc     : {r['vipdoc']}")
    print(f"  已比对只数 : {r['checked']:,}（跳过无本源 {r['skipped_no_source']:,}，"
          f"解析异常 {r['errors']:,}）")
    if r.get("details"):
        print("\n  ── 逐只明细（--symbols）:")
        print(f"  {'symbol':<8}{'市场':<5}{'锚点日':<12}{'DB close':>12}"
              f"{'本源 close':>12}{'DB行':>8}{'本源行':>8}  结果")
        for x in r["details"]:
            dbc = "—" if x["db_close"] is None else f"{x['db_close']:.3f}"
            src = "—" if x["src_close"] is None else f"{x['src_close']:.3f}"
            state = "✓" if not x["violations"] else f"✗ {','.join(x['violations'])}"
            print(f"  {x['symbol']:<8}{x['market']:<5}{x['anchor_date']:<12}"
                  f"{dbc:>12}{src:>12}{x['db_rows']:>8}{x['src_rows']:>8}  {state}")
    v = r["violations"]
    if not v:
        print("\n结论：ok ✓  全部符合「锚点相等 + 行数相等」，未发现错源污染。")
        return
    print(f"\n结论：✗ 发现 {len(v)} 只违规（错源污染 / 行数不一致）")
    print(f"  {'symbol':<8}{'市场':<5}{'锚点日':<12}{'DB close':>12}"
          f"{'本源 close':>12}{'比值':>10}{'DB行':>8}{'本源行':>8}  问题")
    for x in v[:_MAX_LIST]:
        ratio = "—" if x["ratio"] is None else f"{x['ratio']:.3f}"
        dbc = "—" if x["db_close"] is None else f"{x['db_close']:.3f}"
        src = "—" if x["src_close"] is None else f"{x['src_close']:.3f}"
        print(f"  {x['symbol']:<8}{x['market']:<5}{x['anchor_date']:<12}"
              f"{dbc:>12}{src:>12}{ratio:>10}{x['db_rows']:>8}{x['src_rows']:>8}"
              f"  {','.join(x['kinds'])}")
    if len(v) > _MAX_LIST:
        print(f"  … 另有 {len(v) - _MAX_LIST} 只")
    print("\n⚠ 不要自行修复数据：请先把上述清单报给数据 owner 复核。")


def main(argv=None) -> int:
    """CLI 入口：0 干净 / 2 违规 / 1 运行异常。"""
    ap = argparse.ArgumentParser(
        description="daily_kline 与 TDX .day 本源一致性哨兵（只读）")
    ap.add_argument("--vipdoc", default=DEFAULT_VIPDOC)
    ap.add_argument("--db", default="",
                    help="体检指定库文件（默认生产库 config.DB_PATH）")
    ap.add_argument("--symbols", default="", help="只查这些代码（逗号分隔）")
    ap.add_argument("--limit", type=int, default=0, help="只查前 N 只（冒烟用）")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    if args.db:
        db_path = args.db
    else:
        from config import DB_PATH
        db_path = DB_PATH
    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()] or None

    try:
        result = run_check(db_path, args.vipdoc, symbols, limit=args.limit,
                           progress=not args.json)
    except Exception as e:  # 运行异常 → exit 1
        print(f"✗ 运行失败：{type(e).__name__}: {e}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        _print_summary(result)
    return 0 if result["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
