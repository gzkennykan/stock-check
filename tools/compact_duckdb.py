"""整理 DuckDB 体积：把库复制到一个新文件，让死块自然消失。

背景：复权改造期间 daily_kline / adjust_factor 各被整表重写 4~6 次，
DuckDB 旧版本块没回到空闲表（PRAGMA database_size 显示 free_blocks 只有 232），
文件 1233.5 MB 里真实数据仅 ~282 MB。VACUUM 对这种情况无效（实测回收 0），
唯一可靠办法是 COPY FROM DATABASE 到新文件。

用法：
    python tools/compact_duckdb.py            # 生成 *_new.duckdb，不替换
    python tools/compact_duckdb.py --apply    # 校验后替换（旧的存为 .bak-bloat）
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
DB = _ROOT / "data_cache" / "stock_system.duckdb"
MB = 1048576.0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="校验后替换原库")
    ap.add_argument("--keep-bak", action="store_true", help="替换时保留 .bak-bloat")
    args = ap.parse_args()

    import duckdb

    new = DB.with_name(DB.stem + "_new.duckdb")
    bak = DB.with_name(DB.stem + ".duckdb.bak-bloat")
    if new.exists():
        new.unlink()

    t0 = time.time()
    con = duckdb.connect()
    con.execute(f"ATTACH '{DB.as_posix()}' AS src (READ_ONLY)")
    con.execute(f"ATTACH '{new.as_posix()}' AS dst")
    con.execute("COPY FROM DATABASE src TO dst")
    # 移除与主键完全重复的索引（database.py 已不再创建；实测占 78.2 MB 且从未被使用）
    con.execute("DROP INDEX IF EXISTS dst.main.idx_adjust_factor_symbol")
    con.execute("DETACH dst")
    con.execute("DETACH src")
    con.close()

    old_sz, new_sz = DB.stat().st_size, new.stat().st_size
    print("原库  %.1f MB" % (old_sz / MB))
    print("新库  %.1f MB" % (new_sz / MB))
    print("节省  %.1f MB (%.1f%%)" % ((old_sz - new_sz) / MB,
                                      100.0 * (old_sz - new_sz) / old_sz))
    print("耗时  %.0fs" % (time.time() - t0))

    # 校验：表数 + 关键表行数 + 抽样数值
    con = duckdb.connect(new.as_posix())
    ok = True
    tables = [r[0] for r in con.execute(
        "SELECT table_name FROM duckdb_tables() WHERE NOT internal").fetchall()]
    print("\n表数 %d" % len(tables))
    for t in ("daily_kline", "adjust_factor", "xdxr_event", "xdxr_calibration"):
        n = con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
        print("  %-18s %12s 行" % (t, f"{n:,}"))
        if t == "daily_kline" and n != 6_106_596:
            ok = False
            print("    ✗ 行数不符")
    for sym in ("000001", "600519", "300908"):
        r = con.execute(
            "SELECT trade_date, round(close,4) FROM daily_kline "
            "WHERE trim(symbol)=? ORDER BY trade_date DESC LIMIT 1", [sym]).fetchone()
        print("  %s 最新: %s  close=%s" % (sym, r[0], r[1]))
    con.close()

    if not ok:
        print("\n校验未通过，已保留原库，新库路径:", new)
        return 1

    if not args.apply:
        print("\n[dry-run] 未替换。加 --apply 生效。新库:", new)
        return 0

    os.replace(DB, bak)
    os.replace(new, DB)
    print("\n已替换：原库存为 %s" % bak.name)
    print("现库 %.1f MB" % (DB.stat().st_size / MB))
    if not args.keep_bak and bak.exists():
        bak.unlink()
        print("已删除 %s" % bak.name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
