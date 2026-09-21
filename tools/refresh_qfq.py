"""新除权发生后的增量刷新（让前复权长期保持正确，而不是一次性修复）。

daily_kline 物化的是前复权价，而前复权以「最新」为锚 —— 某只股票一旦发生
新的分红/送转，它的**整条历史**都要按新锚点重算（其他股票不受影响，因为
adj[L] 是每股独立的）。

本脚本做两件事：
  (a) 为新交易日补齐 adj 因子行（延续上一交易日的因子值）
  (b) 对「自上次刷新以来发生了新除权」的股票，从 TDX .day 原始价 + 最新因子
      重算全历史并覆盖 daily_kline，同时更新这些股票的 adjust_factor

日常成本极低：没有新除权时只需做 (a)，几行数据；除权季也只涉及当天除权的
那几十只股票。

用法
----
    python tools/refresh_qfq.py              # 增量刷新（默认）
    python tools/refresh_qfq.py --dry-run    # 只报告会刷新哪些股票
    python tools/refresh_qfq.py --all        # 忽略水位线，全量刷新（慢，约 2 分钟）
    python tools/refresh_qfq.py --symbols 300908,301237
"""
from __future__ import annotations

import argparse
import importlib.util
import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

WATERMARK_KEY = "last_refresh"
# 回看窗口：除权日落在「上次刷新 − LOOKBACK_DAYS」之后的重算一遍。
# 用回看而非「最大已处理事件日」是因为：gbbq 收录了**已公告但未发生**的未来除权，
# 若按最大事件日推进水位线，那些未来事件会被永久跳过（其除权日 < 已处理水位线）。
# 重算同一事件是幂等的，多算几次无害。
LOOKBACK_DAYS = 30

# 默认 vipdoc（券商客户端数据目录）。CLI 与 app.py 启动流程共用同一份字面量，
# 避免两处各写一遍后悄悄漂移。
DEFAULT_VIPDOC = r"C:\zd_zxzq_gm\vipdoc"


def _load_adj_module():
    """复用 build_adj_factor.py 中的 compute_adj（tools/ 不是包，用 importlib 加载）。"""
    p = _ROOT / "tools" / "build_adj_factor.py"
    spec = importlib.util.spec_from_file_location("_baf", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _ensure_state_table(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS qfq_state (
            k          VARCHAR(50) PRIMARY KEY,
            v          VARCHAR(200),
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)


def _get_watermark(conn) -> str:
    r = conn.execute("SELECT v FROM qfq_state WHERE k = ?", [WATERMARK_KEY]).fetchone()
    return r[0] if r and r[0] else "1970-01-01"


def _set_watermark(conn, v: str):
    conn.execute(
        "INSERT OR REPLACE INTO qfq_state (k, v, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
        [WATERMARK_KEY, v])


def append_missing_adj(conn) -> int:
    """(a) 为 daily_kline 中有、但 adjust_factor 中没有的日期补齐因子行。"""
    d = conn.execute("""
        SELECT k.symbol, k.trade_date
        FROM daily_kline k
        LEFT JOIN adjust_factor f
               ON f.symbol = k.symbol AND f.trade_date = k.trade_date
        WHERE f.symbol IS NULL
        ORDER BY k.symbol, k.trade_date
    """).df()
    if d.empty:
        return 0
    # 每只股票「该日期之前最后一个已知因子」
    last = conn.execute("""
        SELECT symbol, trade_date, factor FROM adjust_factor
        ORDER BY symbol, trade_date
    """).df()
    import pandas as pd
    last["trade_date"] = pd.to_datetime(last["trade_date"])
    d["trade_date"] = pd.to_datetime(d["trade_date"])
    merged = pd.merge_asof(d.sort_values("trade_date"),
                           last.sort_values("trade_date"),
                           on="trade_date", by="symbol", direction="backward")
    merged["factor"] = merged["factor"].fillna(1.0)
    conn.execute("BEGIN")
    try:
        conn.executemany(
            "INSERT OR REPLACE INTO adjust_factor (symbol, trade_date, factor) VALUES (?, ?, ?)",
            [(r.symbol, r.trade_date.date(), float(r.factor))
             for r in merged.itertuples()])
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return len(merged)


def refresh_symbols(conn, symbols: list[str], baf, vipdoc: Path) -> int:
    """(b) 对指定股票：读 .day 原始价 → 按最新因子重算 qfq → 覆盖 daily_kline。

    🔴 文件解析必须走 resolve_day_file（市场感知）。曾经按 ("sh","sz","bj") 顺序
    取第一个存在的文件，对沪深撞码的 000xxx 取到了 sh 侧的上证指数，
    把指数点位写进股票 K 线（已实际污染 4 只）。详见 tdx_reader.resolve_day_file。
    """
    from data.database import to_qfq, insert_kline
    from data.tdx_reader import parse_day_file, resolve_day_file

    done = 0
    for sym in symbols:
        resolved = resolve_day_file(vipdoc, sym)
        if resolved is None:
            continue
        _mkt, p = resolved
        raw = parse_day_file(p)
        if raw is None or raw.empty:
            continue

        ev = conn.execute(
            "SELECT ex_date, cash_per10, share_per10, pg_price, pg_per10 "
            "FROM xdxr_event WHERE symbol = ? AND category = 1 ORDER BY ex_date",
            [sym]).df()
        import pandas as pd
        dates = raw.index.to_pydatetime()
        closes = raw["close"].to_numpy(dtype=float)
        ev["ex_date"] = pd.to_datetime(ev["ex_date"])
        events = [(r.ex_date, r.cash_per10, r.share_per10, r.pg_price, r.pg_per10)
                  for r in ev.itertuples()]
        first = pd.Timestamp(dates[0])
        events = [e for e in events if e[0] > first]

        # 人工标注：先读回本股票已登记的 manual 集合，传给 compute_adj 跳过校准；
        # 下面 DELETE FROM xdxr_calibration 之后要按它回填，别把标注删丢了。
        manual_notes = {
            baf.norm_ex_date(d): nt
            for d, nt in conn.execute(
                "SELECT ex_date, note FROM xdxr_calibration "
                "WHERE symbol = ? AND manual", [sym]).fetchall()
        }
        skip_calib = {(sym, k) for k in manual_notes}

        import numpy as np
        adj, _applied, _skipped, calibs = baf.compute_adj(
            np.array(dates), closes, events, symbol=sym, skip_calib=skip_calib)
        adj_s = pd.Series(adj, index=raw.index)

        # 覆盖 adjust_factor + 校准记录
        conn.execute("BEGIN")
        try:
            conn.execute("DELETE FROM adjust_factor WHERE symbol = ?", [sym])
            conn.executemany(
                "INSERT INTO adjust_factor (symbol, trade_date, factor) VALUES (?, ?, ?)",
                [(sym, d.date(), float(a)) for d, a in zip(raw.index, adj)])
            conn.execute("DELETE FROM xdxr_calibration WHERE symbol = ?", [sym])
            if calibs:
                conn.executemany(
                    "INSERT OR REPLACE INTO xdxr_calibration "
                    "(symbol, ex_date, c_prev, c_theory, c_obs, "
                    " step_theory, step_used, resid, manual, note) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [(sym,
                      c["ex_date"].date() if hasattr(c["ex_date"], "date")
                      else c["ex_date"],
                      float(c["c_prev"]), float(c["c_theory"]), float(c["c_obs"]),
                      float(c["step_theory"]), float(c["step_used"]),
                      float(c["resid"]),
                      bool(c.get("manual", False)),
                      manual_notes.get(baf.norm_ex_date(c["ex_date"])))
                     for c in calibs])
            # 已登记但本次未产生校准记录的标注 → 补占位行，保证持续生效
            written = {baf.norm_ex_date(c["ex_date"]) for c in calibs}
            for k, nt in manual_notes.items():
                if k in written:
                    continue
                conn.execute(
                    "INSERT OR REPLACE INTO xdxr_calibration "
                    "(symbol, ex_date, manual, note) VALUES (?, ?, TRUE, ?)",
                    [sym, k, nt])
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

        # 🔴 覆盖前先清掉「本源原始价里没有的日期」再 upsert。
        # 指数侧历史含个股停牌日（指数照常交易），这些行是取错数据源时留下的脏行，
        # 只靠 INSERT OR REPLACE 覆盖不掉（会以指数价永久留在 K 线里）。
        # 行数一致时直接跳过 —— 绝大多数股票零开销。
        n_db = conn.execute(
            "SELECT COUNT(*) FROM daily_kline WHERE trim(symbol) = ?", [sym]).fetchone()[0]
        if n_db != len(raw):
            conn.execute("CREATE OR REPLACE TEMP TABLE _refresh_dates (d DATE)")
            conn.executemany("INSERT INTO _refresh_dates VALUES (?)",
                             [(d,) for d in raw.index.date])
            conn.execute(
                "DELETE FROM daily_kline WHERE trim(symbol) = ? "
                "AND trade_date NOT IN (SELECT d FROM _refresh_dates)", [sym])
            n_after = conn.execute(
                "SELECT COUNT(*) FROM daily_kline WHERE trim(symbol) = ?",
                [sym]).fetchone()[0]
            print(f"    {sym}: 清理非本源残留 {n_db - n_after} 行"
                  f"（{n_db} → {n_after}，本源 {len(raw)} 行）")

        qfq = to_qfq(raw[["open", "high", "low", "close", "volume", "amount"]].copy(), adj_s)
        insert_kline(sym, qfq, source="qfq")
        done += 1
    return done


def run_incremental(vipdoc: str | Path | None = None, *, all_: bool = False,
                    symbols: list[str] | None = None, dry_run: bool = False,
                    conn=None) -> dict:
    """执行一次增量刷新 —— CLI（main）与 app.py 启动流程**共用这一段**。

    逻辑收在这里、而不是让 app.py 自己再拼一遍，是为了保证「命令行跑的」和
    「应用启动时跑的」永远是同一段代码，不会两处漂移。

    conn 为 None 时自己取连接（get_connection() 是进程级单例，其 close() 是
    no-op，因此这里关不关都不影响别的线程）；传入则由调用方负责生命周期。

    返回 dict：watermark / window / symbols_n / added / refreshed /
    dry_run / seconds。
    """
    from data.database import get_connection, _ensure_tables

    vp = Path(vipdoc) if vipdoc else Path(DEFAULT_VIPDOC)
    own_conn = conn is None
    if own_conn:
        conn = get_connection()
    t0 = time.time()
    try:
        _ensure_tables(conn)
        _ensure_state_table(conn)
        wm = _get_watermark(conn)
        print(f"水位线 last_event_date = {wm}")

        if symbols:
            syms = [s.strip() for s in symbols if s and s.strip()]
            window = "(显式指定)"
        else:
            today = time.strftime("%Y-%m-%d")
            if all_:
                window = "(全量)"
                syms = [r[0] for r in conn.execute(
                    "SELECT DISTINCT symbol FROM daily_kline ORDER BY symbol").fetchall()]
            else:
                import datetime as _dt
                since = (_dt.date.fromisoformat(wm)
                         - _dt.timedelta(days=LOOKBACK_DAYS)).isoformat()
                window = f"ex_date > {since} 且 <= {today}"
                syms = [r[0] for r in conn.execute(
                    "SELECT DISTINCT e.symbol FROM xdxr_event e "
                    "JOIN daily_kline k ON k.symbol = e.symbol "
                    "WHERE e.category = 1 AND e.ex_date > ? AND e.ex_date <= ? "
                    "ORDER BY e.symbol", [since, today]).fetchall()]
                print(f"回看窗口：{window}")
        print(f"待刷新股票 {len(syms)} 只" + (f"（示例 {syms[:8]}）" if syms else ""))

        if dry_run:
            print("\n[dry-run] 未写库。")
            return {"watermark": wm, "window": window, "symbols_n": len(syms),
                    "added": 0, "refreshed": 0, "dry_run": True,
                    "seconds": time.time() - t0}

        # (a) 补因子
        n = append_missing_adj(conn)
        print(f"(a) 补齐因子行 {n:,} 行")

        # (b) 重算受影响股票
        k = 0
        if syms:
            baf = _load_adj_module()
            k = refresh_symbols(conn, syms, baf, vp)
            print(f"(b) 重算前复权 {k:,} 只")

        # 🔴 水位线记「已刷新到哪个**交易日**」，不是日历今天。
        # 记日历今天会出错：若某次刷新时当日数据还没下载（kmax < 今天），水位线会
        # 跑到数据前面；之后用户下载了当日数据，kmax == 水位线 → 消费方（如
        # app.py::_qfq_gap）误判「无需刷新」→ 除权股永远挂在旧锚点上。
        krow = conn.execute("SELECT MAX(trade_date) FROM daily_kline").fetchone()
        wm_new = str(krow[0]) if krow and krow[0] else time.strftime("%Y-%m-%d")
        _set_watermark(conn, wm_new)
        secs = time.time() - t0
        print(f"完成，耗时 {secs:.0f}s（水位线 → {wm_new}）")
        return {"watermark": wm, "window": window, "symbols_n": len(syms),
                "added": n, "refreshed": k, "dry_run": False, "seconds": secs}
    finally:
        if own_conn:
            conn.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--all", action="store_true", help="忽略水位线，全量刷新")
    ap.add_argument("--symbols", default="")
    ap.add_argument("--vipdoc", default=DEFAULT_VIPDOC)
    args = ap.parse_args()

    run_incremental(args.vipdoc, all_=args.all,
                    symbols=args.symbols.split(",") if args.symbols else None,
                    dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
