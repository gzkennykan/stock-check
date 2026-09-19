"""从本机通达信股本变迁文件构建除权除息事件表 xdxr_event。

数据源：C:\\zd_zxzq_gm\\T0002\\hq_cache\\gbbq（通达信「盘后数据下载 → 除权除息数据」产物）
解密：pytdx.reader.gbbq_reader.GbbqReader（pytdx 内置密钥，纯本地，无需联网）

用法：
    python tools/build_xdxr_from_gbbq.py            # 重建全表
    python tools/build_xdxr_from_gbbq.py --dry-run  # 只解析统计，不写库

为什么要本地化：
    前复权以「最新」为锚，任何一次新除权都会让整条历史全部改变，所以
    daily_kline 只存原始价、因子在读取时按当前锚点计算。因子必须由本机可随时
    刷新的除权事件表驱动，否则就退化成「定期联网重抓」，既慢又会过期。
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

# 保证可从任意 cwd 运行
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# 通达信安装目录：按常见路径依次探测
_CANDIDATE_GBBQ = [
    r"C:\zd_zxzq_gm\T0002\hq_cache\gbbq",
    r"C:\new_tdx\T0002\hq_cache\gbbq",
    r"C:\TdxW\T0002\hq_cache\gbbq",
]

# category=1 为「分红/送转方案」，其余为股本变动
_CAT_SCHEME = 1
_CAT_SHARE_CHANGE = (2, 3, 5, 8, 9, 10, 11, 12, 13, 14, 15)


def locate_gbbq(explicit: str | None = None) -> Path:
    if explicit:
        p = Path(explicit)
        if not p.exists():
            raise SystemExit(f"指定的 gbbq 文件不存在: {p}")
        return p
    for c in _CANDIDATE_GBBQ:
        p = Path(c)
        if p.exists():
            return p
    raise SystemExit(
        "未找到通达信 gbbq 文件。已尝试:\n  " + "\n  ".join(_CANDIDATE_GBBQ)
        + "\n请确认通达信已执行「盘后数据下载 → 除权除息数据」，或用 --gbbq 指定路径。"
    )


def parse_gbbq(path: Path):
    from pytdx.reader.gbbq_reader import GbbqReader

    t = time.time()
    df = GbbqReader().get_df(str(path))
    return df, time.time() - t


def build_records(df) -> list[tuple]:
    """gbbq DataFrame → xdxr_event 行元组。"""
    rows: list[tuple] = []
    seen: set[tuple] = set()
    dup = 0
    bad_date = 0

    for r in df.itertuples(index=False):
        code = str(getattr(r, "code", "")).strip()
        if len(code) != 6 or not code.isdigit():
            continue
        dt = int(getattr(r, "datetime", 0))
        if dt < 19900101 or dt > 29991231:
            bad_date += 1
            continue
        y, m, d = dt // 10000, (dt // 100) % 100, dt % 100
        if not (1 <= m <= 12 and 1 <= d <= 31):
            bad_date += 1
            continue
        ex_date = f"{y:04d}-{m:02d}-{d:02d}"

        cat = int(getattr(r, "category", 0))
        hongli = float(getattr(r, "hongli_panqianliutong", 0.0) or 0.0)
        peigujia = float(getattr(r, "peigujia_qianzongguben", 0.0) or 0.0)
        songgu = float(getattr(r, "songgu_qianzongguben", 0.0) or 0.0)
        peigu_hou = float(getattr(r, "peigu_houzongguben", 0.0) or 0.0)

        if cat == _CAT_SCHEME:
            # 方案：hongli=每10股派息(元) songgu=每10股送转(股)
            #       peigujia=配股价(元)  peigu_hou=每10股配股(股)
            rec = (code, ex_date, cat, hongli, songgu, peigujia, peigu_hou, None, None)
        elif cat in _CAT_SHARE_CHANGE:
            # 股本变动：peigujia=前总股本(万股)  peigu_hou=后总股本(万股)
            rec = (code, ex_date, cat, None, None, None, None, peigujia, peigu_hou)
        else:
            rec = (code, ex_date, cat, None, None, None, None, None, None)

        key = (code, ex_date, cat)
        if key in seen:
            dup += 1
            continue
        seen.add(key)
        rows.append(rec)

    return rows, dup, bad_date


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--gbbq", default=None, help="gbbq 文件路径（默认自动探测）")
    ap.add_argument("--dry-run", action="store_true", help="只解析统计，不写库")
    args = ap.parse_args()

    path = locate_gbbq(args.gbbq)
    print(f"gbbq: {path}  ({path.stat().st_size:,} bytes)")

    df, secs = parse_gbbq(path)
    rows, dup, bad_date = build_records(df)
    print(f"解析 {len(df):,} 条，耗时 {secs:.1f}s")
    print(f"有效事件 {len(rows):,} 条，涉及 {len({r[0] for r in rows}):,} 只股票")
    print(f"丢弃：重复键 {dup:,}，非法日期 {bad_date:,}")

    # 分类统计
    from collections import Counter
    cc = Counter(r[2] for r in rows)
    print("category 分布:", dict(sorted(cc.items())))

    if args.dry_run:
        print("\n[dry-run] 未写库。")
        # 打印一只已知样本便于人工核对
        for r in rows:
            if r[0] == "600519" and r[1].startswith("2026"):
                print("  样本 600519:", r)
        return 0

    from data.database import get_connection, _ensure_tables

    conn = get_connection()
    try:
        _ensure_tables(conn)
        conn.execute("BEGIN")
        try:
            conn.execute("DELETE FROM xdxr_event")
            conn.executemany(
                "INSERT INTO xdxr_event "
                "(symbol, ex_date, category, cash_per10, share_per10, "
                " pg_price, pg_per10, sh_before, sh_after) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        n = conn.execute("SELECT count(*) FROM xdxr_event").fetchone()[0]
        s = conn.execute("SELECT count(DISTINCT symbol) FROM xdxr_event").fetchone()[0]
        latest = conn.execute("SELECT max(ex_date) FROM xdxr_event").fetchone()[0]
        print(f"\n已写入 xdxr_event: {n:,} 行 / {s:,} 只股票，最新除权日 {latest}")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
