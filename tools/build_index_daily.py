"""增量构建基准指数日线表 index_daily（幂等，可重复运行）。

取数链路
--------
对 config.BENCHMARK_INDEXES 注册的两个指数（沪深300 / 中证500）：
    ak.stock_zh_index_daily(symbol=<市场限定形式 sh000300/sh000905>) 取全历史
    -> 只 UPSERT 库内该 symbol 的 MAX(trade_date) 之后的行
    -> 重复运行结果不变（增量 + 幂等）

设计约束
--------
- symbol 必须用市场限定形式（sh000300），从 config.BENCHMARK_INDEXES 读，
  **不硬编码两遍**，与 data/database.py 的 INDEX_SYMBOLS 单一事实来源一致。
- 独立表 index_daily，绝不写进 daily_kline（否则与个股主键冲突）。
- 输出纯 ASCII 摘要（symbol / 新增行数 / 库内总行数 / 最新日期），
  供 sync_daily.bat 的日志段消费。
- 失败非零退出 + 明确错误，不静默通过。

用法
----
    python tools/build_index_daily.py                 # 增量同步两个指数
    python tools/build_index_daily.py --force         # 全量重刷（仍走 UPSERT，幂等）
    python tools/build_index_daily.py --symbol 000300 # 只同步单个（接受裸6位/市场限定/中文名）
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import pandas as pd
from config import BENCHMARK_INDEXES
from data.database import (
    get_connection, _ensure_tables,
    get_index_latest_date, insert_index_kline, resolve_index_symbol,
)


def _fetch_index_full(market_sym: str):
    """联网取单指数全历史，返回 index=date、含 OHLCV 的 DataFrame（升序）。"""
    import akshare as ak
    raw = ak.stock_zh_index_daily(symbol=market_sym)
    if raw is None or raw.empty:
        raise RuntimeError(f"ak.stock_zh_index_daily({market_sym!r}) 返回空")
    df = raw.copy()
    df["date"] = pd.to_datetime(df["date"])
    df = df.set_index("date")
    df = df[["open", "high", "low", "close", "volume"]].sort_index()
    return df


def _sync_one(code: str, force: bool) -> dict:
    """同步单个指数。返回摘要 dict。"""
    # code 可能是裸6位/市场限定/中文名，统一解析
    market_sym = resolve_index_symbol(code)
    name = None
    for _code, (_sym, _name) in BENCHMARK_INDEXES.items():
        if _sym == market_sym:
            name = _name
            break

    latest = get_index_latest_date(market_sym)
    df = _fetch_index_full(market_sym)

    if latest is not None and not force:
        cutoff = pd.Timestamp(latest)
        new_rows = df[df.index > cutoff]
    else:
        new_rows = df

    added = 0
    if not new_rows.empty:
        added = insert_index_kline(market_sym, new_rows, source="akshare_index")

    conn = get_connection(read_only=True)
    try:
        total = conn.execute(
            "SELECT COUNT(*) FROM index_daily WHERE trim(symbol) = ?", [market_sym]
        ).fetchone()[0]
        new_latest = get_index_latest_date(market_sym)
    finally:
        conn.close()

    return {
        "symbol": market_sym,
        "name": name or market_sym,
        "added": added,
        "total": total,
        "latest": str(new_latest) if new_latest else "",
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="增量构建基准指数日线表 index_daily")
    ap.add_argument("--force", action="store_true", help="全量重刷（UPSERT，幂等）")
    ap.add_argument("--symbol", default=None,
                    help="只同步单个指数（裸6位/市场限定/中文名）；默认全部")
    args = ap.parse_args()

    if args.symbol:
        targets = [args.symbol]
    else:
        targets = list(BENCHMARK_INDEXES.keys())

    conn = get_connection()
    try:
        _ensure_tables(conn)  # 幂等建表
    finally:
        conn.close()

    print("=== build_index_daily: 基准指数日线增量同步 ===")
    rc = 0
    for code in targets:
        try:
            r = _sync_one(code, args.force)
        except Exception as e:
            # 单个失败不影响其它；汇总后非零退出
            print(f"[FAIL] symbol={code} error={e}")
            rc = 1
            continue
        # 纯 ASCII 摘要（symbol / 新增行数 / 库内总行数 / 最新日期）
        print(f"[OK] {r['symbol']} ({r['name']}) "
              f"added={r['added']} total={r['total']} latest={r['latest']}")

    if rc != 0:
        print("build_index_daily: 存在失败，退出码 1")
    return rc


if __name__ == "__main__":
    sys.exit(main())
