# -*- coding: utf-8 -*-
"""
通达信 (TDX) 分钟线 (.lc1) 二进制解析器 + 5 分钟聚合 + DuckDB 入库

二进制格式（本机实测验证，2026-09-28）：
    每条 32 字节，struct 格式 '<H H f f f f f I I'
    ┌────────┬────────┬───────────────────────┬─────────┬────────┬──────┐
    │ date   │ time   │ open high low close   │ amount  │ volume │ rsv  │
    │ uint16 │ uint16 │ float32 × 4           │ float32 │ uint32 │ u32  │
    └────────┴────────┴───────────────────────┴─────────┴────────┴──────┘
    date: (year - 2004) * 2048 + month * 100 + day
    time: 当日分钟数（571 = 09:31，900 = 15:00）

重要：通达信「盘后数据下载」只会把 **1 分钟线**写入 vipdoc/*/minline/*.lc1，
5/15/30/60 分钟线由客户端用 1 分钟线实时合成，**不落盘**。
因此 5 分钟线必须由本模块自行聚合。

注意：.lc1 存的是**不复权原始价**，跨除权日会有跳空，回测前需自行复权。
"""
from __future__ import annotations

import os
import struct
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

# ─────────────────────────── 常量 ───────────────────────────
LC1_FMT = "<HHfffffII"
LC1_SIZE = 32

# 通达信 vipdoc 候选路径（可按实际安装调整）
DEFAULT_VIPDOC_CANDIDATES = [
    "C:/zd_zxzq_gm/vipdoc",
    "C:/中信证券至信版/vipdoc",
    "C:/new_zxzq/vipdoc",
]

MARKETS = ("sh", "sz", "bj")


def get_vipdoc_path(custom: str | None = None) -> Path | None:
    if custom:
        p = Path(custom)
        return p if p.is_dir() else None
    for c in DEFAULT_VIPDOC_CANDIDATES:
        p = Path(c)
        if p.is_dir():
            return p
    return None


def decode_date(date_raw: int) -> tuple[int, int, int]:
    """date_raw -> (year, month, day)；编码 = (y-2004)*2048 + m*100 + d"""
    y = 2004 + date_raw // 2048
    r = date_raw % 2048
    return y, r // 100, r % 100


def decode_time(time_raw: int) -> tuple[int, int]:
    return time_raw // 60, time_raw % 60


# ─────────────────────────── 解析 ───────────────────────────
def parse_lc1_file(file_path: str | Path) -> pd.DataFrame | None:
    """解析单个 .lc1 文件，返回 1 分钟 OHLCV DataFrame（datetime 索引）"""
    file_path = Path(file_path)
    if not file_path.exists() or file_path.stat().st_size < LC1_SIZE:
        return None
    raw = file_path.read_bytes()
    n = len(raw) // LC1_SIZE
    arr = np.frombuffer(raw[: n * LC1_SIZE], dtype=np.dtype([
        ("date_raw", "<u2"), ("time_raw", "<u2"),
        ("open", "<f4"), ("high", "<f4"), ("low", "<f4"), ("close", "<f4"),
        ("amount", "<f4"), ("volume", "<u4"), ("rsv", "<u4"),
    ]))

    # 日期/时间解码全部向量化（逐条 Python 循环在亿级记录上会慢 5 倍以上）
    dr = arr["date_raw"].astype(np.int32)
    y = 2004 + dr // 2048
    r = dr % 2048
    mo = r // 100
    dy = r % 100
    hh = (arr["time_raw"] // 60).astype(np.int32)
    mi = (arr["time_raw"] % 60).astype(np.int32)

    df = pd.DataFrame({
        "open": arr["open"], "high": arr["high"], "low": arr["low"], "close": arr["close"],
        "volume": arr["volume"], "amount": arr["amount"],
    })
    df["ts"] = pd.to_datetime({"year": y, "month": mo, "day": dy, "hour": hh, "minute": mi})
    df = df[(df["ts"].dt.hour >= 9) & (df["ts"].dt.hour <= 15)]  # 过滤异常时间戳
    if df.empty:
        return None
    # 同一 ts 去重（防止取消重下导致重叠）
    df = df.drop_duplicates(subset=["ts"], keep="last").sort_values("ts")
    # 成交量/额为 0 的占位 bar（如 14:59 空档）剔除，避免污染聚合结果
    df = df[(df["volume"] > 0) | (df["amount"] > 0)]
    return df.reset_index(drop=True)


def parse_filename(file_name: str) -> tuple[str, str] | None:
    """sh600036.lc1 -> ('sh', '600036')"""
    stem = Path(file_name).stem
    for m in MARKETS:
        if stem.startswith(m) and len(stem) > len(m):
            return m, stem[len(m):]
    return None


def scan_minline(vipdoc: str | Path, markets=MARKETS) -> list[dict]:
    """扫描 minline 目录下所有 .lc1 文件"""
    vipdoc = Path(vipdoc)
    out = []
    for mkt in markets:
        d = vipdoc / mkt / "minline"
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.lc1")):
            info = parse_filename(f.name)
            if not info:
                continue
            out.append({"market": info[0], "symbol": info[1], "path": f,
                        "size": f.stat().st_size})
    return out


# ─────────────────────────── 聚合 ───────────────────────────
def aggregate(df: pd.DataFrame, minutes: int = 5) -> pd.DataFrame:
    """1 分钟线聚合为 N 分钟线。
    按自然时间切分（A股 09:31-11:30 / 13:01-15:00 两段各自独立成桶）。"""
    if minutes <= 1:
        return df.copy()
    d = df.copy()
    d["date"] = d["ts"].dt.date
    # 以当日开盘后经过的分钟数为桶号；午休用 session 标记隔离
    d["mins"] = d["ts"].dt.hour * 60 + d["ts"].dt.minute
    d["session"] = np.where(d["ts"].dt.hour < 12, 0, 1)
    # 锚点：上午 9:31(571) / 下午 13:01(781)
    anchor = np.where(d["session"] == 0, 571, 781)
    d["bucket"] = (d["mins"] - anchor) // minutes
    g = d.groupby(["date", "session", "bucket"], sort=True)
    out = g.agg(
        ts=("ts", "first"),
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", "sum"),
        amount=("amount", "sum"),
    ).reset_index(drop=True)
    return out.sort_values("ts").reset_index(drop=True)


# ─────────────────────────── 入库 ───────────────────────────
DDL = """
CREATE TABLE IF NOT EXISTS min_kline (
    symbol     VARCHAR NOT NULL,
    market     VARCHAR NOT NULL,
    period     VARCHAR NOT NULL,
    ts         TIMESTAMP NOT NULL,
    trade_date DATE NOT NULL,
    open       DOUBLE,
    high       DOUBLE,
    low        DOUBLE,
    close      DOUBLE,
    volume     BIGINT,
    amount     DOUBLE,
    -- 主键必须含 market：sh000001(上证指数) 与 sz000001(平安银行) 6 位代码相同
    PRIMARY KEY (symbol, market, period, ts)
);
CREATE INDEX IF NOT EXISTS idx_min_kline_date ON min_kline (period, trade_date);
"""


def import_to_duckdb(files: list[dict], db_path: str | Path,
                     periods: tuple[int, ...] = (5,),
                     batch_commit: int = 200, verbose: bool = True) -> dict:
    """解析 .lc1 -> 聚合 -> 写入 DuckDB（独立库，不与日线库混用）"""
    import duckdb

    con = duckdb.connect(str(db_path))
    con.execute(DDL)

    stats = {"files": 0, "rows_1m": 0, "rows": {p: 0 for p in periods},
             "errors": [], "skipped": 0}
    buf: dict[int, list] = {p: [] for p in periods}

    def flush(force=False):
        for p, rows in buf.items():
            if rows and (len(rows) > 200_000 or force):
                df = pd.concat(rows, ignore_index=True)
                con.register("_tmp", df)
                con.execute(f"""
                    INSERT OR REPLACE INTO min_kline
                    SELECT symbol, market, '{p}m', ts, CAST(ts AS DATE),
                           open, high, low, close, volume, amount
                    FROM _tmp
                """)
                con.unregister("_tmp")
                stats["rows"][p] += len(df)
                buf[p] = []

    for i, f in enumerate(files, 1):
        try:
            d1 = parse_lc1_file(f["path"])
        except Exception as e:
            stats["errors"].append(f"{f['path'].name}: {e}")
            continue
        if d1 is None or d1.empty:
            stats["skipped"] += 1
            continue
        stats["files"] += 1
        stats["rows_1m"] += len(d1)
        for p in periods:
            d = aggregate(d1, p)
            d["symbol"] = f["symbol"]
            d["market"] = f["market"]
            buf[p].append(d)
        if i % batch_commit == 0:
            flush()
            if verbose:
                print(f"  ...{i}/{len(files)} 已处理", flush=True)

    flush(force=True)
    con.commit()
    con.close()
    return stats


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="通达信 .lc1 分钟线 -> DuckDB")
    ap.add_argument("--vipdoc", default=None, help="vipdoc 目录（默认自动探测）")
    ap.add_argument("--db", default=None, help="输出的 minute.duckdb 路径")
    ap.add_argument("--periods", default="5", help="聚合周期，逗号分隔，如 5,15,30")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 个文件（测试用）")
    args = ap.parse_args()

    vp = get_vipdoc_path(args.vipdoc)
    if vp is None:
        raise SystemExit("未找到通达信 vipdoc 目录")
    files = scan_minline(vp)
    print(f"扫描到 {len(files)} 个 .lc1 文件（vipdoc={vp}）")
    if args.limit:
        files = files[: args.limit]
        print(f"测试模式：只处理前 {len(files)} 个")

    db = args.db or str(Path(vp).parent / "minute.duckdb")
    periods = tuple(int(x) for x in args.periods.split(","))
    st = import_to_duckdb(files, db, periods=periods)
    print(f"\n完成：文件 {st['files']}，1分钟原始 {st['rows_1m']:,} 条")
    for p in periods:
        print(f"  {p}分钟线入库 {st['rows'][p]:,} 条")
    print(f"  跳过(空文件) {st['skipped']}，错误 {len(st['errors'])}")
    for e in st["errors"][:5]:
        print("   ERR", e)
    print(f"数据库：{db}")
