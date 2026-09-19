"""把 daily_kline 重灌为「全原始价」（前复权改造第 2 步）。

背景：
    前复权以「最新」为锚，任何一次新除权都会让整条历史全部改变，所以
    daily_kline 必须只存**永不改变的原始价**，前复权在读取时按当前锚点计算。
    TDX .day 本身就是原始价 → 重灌后每日增量同步天然一致，不可能污染历史。

同时修复撞码：
    sh 目录的 000xxx 是上证指数系列（000001=上证指数），与深市主板个股同形。
    按「市场 + 前缀」联合过滤后，指数不再入库。

用法：
    python tools/rebuild_kline_from_tdx.py            # 重灌
    python tools/rebuild_kline_from_tdx.py --dry-run  # 只统计，不写库

注意：运行前应用必须关闭（DuckDB 独占锁）。
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

CHUNK = 200  # 每批股票数


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--vipdoc", default=r"C:\zd_zxzq_gm\vipdoc")
    args = ap.parse_args()

    from data.tdx_reader import scan_vipdoc, parse_day_file
    from data.database import is_target_stock

    t0 = time.time()
    files = scan_vipdoc(args.vipdoc)
    print(f"vipdoc 扫描到 {len(files):,} 个 .day 文件")

    # 🔴 按「市场 + 前缀」过滤：丢弃指数/基金/债券，并排除 sh 目录的 000xxx 上证指数
    targets = [f for f in files if is_target_stock(f["symbol"], f.get("market"))]
    print(f"目标 A 股个股 {len(targets):,} 只（已丢弃指数/基金/债券 "
          f"{len(files) - len(targets):,} 个）")

    by_market: dict[str, int] = {}
    for f in targets:
        by_market[f["market"]] = by_market.get(f["market"], 0) + 1
    print("按市场:", by_market)

    syms = sorted({f["symbol"] for f in targets})
    # 同代码在沪深两市各有文件时，只保留 TDX 个股目录下的那一份（过滤后应已唯一）
    print(f"去重后代码数: {len(syms):,}")

    if args.dry_run:
        print("\n[dry-run] 未写库。前 5 个示例:", syms[:5])
        return 0

    from data.database import get_connection, _ensure_tables, insert_kline_batch

    conn = get_connection()
    try:
        _ensure_tables(conn)

        # 先删掉这批股票的旧行（qfq 与 tdx 混写的历史全部作废）
        print("\n清理旧行 …")
        deleted = 0
        for i in range(0, len(syms), CHUNK):
            chunk = syms[i:i + CHUNK]
            ph = ",".join("?" * len(chunk))
            conn.execute("BEGIN")
            try:
                conn.execute(f"DELETE FROM daily_kline WHERE symbol IN ({ph})", chunk)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            deleted += len(chunk)
            if deleted % 2000 < CHUNK:
                print(f"  已清理 {deleted:,}/{len(syms):,}")
    finally:
        conn.close()

    # 逐批读取并写入原始价
    print("\n写入原始价 …")
    inserted_rows = 0
    ok_syms = 0
    errors: list[str] = []
    t1 = time.time()
    batch: list[dict] = []

    def flush(b: list[dict]) -> int:
        if not b:
            return 0
        n = insert_kline_batch(b)
        return n

    for i, f in enumerate(targets):
        try:
            df = parse_day_file(f["path"])
            if df is None or df.empty:
                continue
            batch.append({"symbol": f["symbol"], "df": df, "source": "tdx"})
            if len(batch) >= CHUNK:
                r = flush(batch)
                inserted_rows += r
                ok_syms += len(batch)
                batch = []
                if ok_syms % 1000 < CHUNK:
                    print(f"  {ok_syms:,}/{len(targets):,}  累计 {inserted_rows:,} 行  "
                          f"{time.time() - t1:.0f}s")
        except Exception as e:
            errors.append(f"{f['symbol']}: {e}")
    r = flush(batch)
    inserted_rows += r
    ok_syms += len(batch)

    print(f"\n完成：{ok_syms:,} 只股票 / {inserted_rows:,} 行，"
          f"耗时 {time.time() - t0:.0f}s，错误 {len(errors)}")
    for e in errors[:10]:
        print("  ERR", e)

    # ── 校验 ──
    print("\n=== 校验 ===")
    conn = get_connection()
    try:
        for r in conn.execute(
            "SELECT source, count(*) AS n, count(DISTINCT symbol) AS s, "
            "min(trade_date), max(trade_date) FROM daily_kline GROUP BY source"
        ).fetchall():
            print("  source 分布:", r)
        total = conn.execute("SELECT count(*) FROM daily_kline").fetchone()[0]
        print("  总行数:", f"{total:,}")
        # 撞码校验：000001 应为平安银行（~11 元），不是上证指数（~3400 点）
        row = conn.execute(
            "SELECT close FROM daily_kline WHERE symbol='000001' "
            "ORDER BY trade_date DESC LIMIT 1"
        ).fetchone()
        print(f"  000001 最新收盘 = {row[0]}  "
              f"({'✓ 平安银行' if row and row[0] < 100 else '✗ 疑似上证指数污染！'})")
        # 指数代码不应存在。注意 000905 曾在这里被误列为指数：中证500 的指数代码
        # 确实是 000905，但 000905 同时是「厦门港务」的真实个股代码 —— 两者代码
        # 空间重叠（任务 #40 撞码污染的根因），所以不能拿它当污染判据。
        for bad in ("000300", "399001", "399006"):
            c = conn.execute(
                "SELECT count(*) FROM daily_kline WHERE symbol=?", [bad]
            ).fetchone()[0]
            print(f"  指数 {bad} 残留行数 = {c}  {'✓' if c == 0 else '✗'}")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
