"""增量构建基准指数日线表 index_daily（幂等，可重复运行）。

取数链路
--------
对 config.BENCHMARK_INDEXES 注册的两个指数（沪深300 / 中证500）：
    ak.stock_zh_index_daily(symbol=<市场限定形式 sh000300/sh000905>) 取全历史
    -> 只 UPSERT 库内该 symbol 的 MAX(trade_date) 之后的行
    -> 重复运行结果不变（增量 + 幂等）

--source tdx（离线）改用本地通达信 vipdoc：
    直接读 <vipdoc>/<mkt>/lday/<market_sym>.day（mkt = market_sym[:2]）
    -> parse_day_file() 解析 -> 同样只 UPSERT MAX(trade_date) 之后的行
    -> source 字段写 "tdx"（与在线路径 "akshare_index" 区分）

🔴 tdx 路径**绝不**经 data.tdx_reader.resolve_day_file()：该函数先过
is_target_stock 会把指数过滤掉，且对裸 6 位码会撞上同码个股（000905 ->
sz000905 厦门港务），历史上曾把指数点位写进个股 K 线。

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
    python tools/build_index_daily.py                 # 增量同步两个指数（akshare）
    python tools/build_index_daily.py --force         # 全量重刷（仍走 UPSERT，幂等）
    python tools/build_index_daily.py --symbol 000300 # 只同步单个（接受裸6位/市场限定/中文名）
    python tools/build_index_daily.py --source tdx    # 离线：从本地 vipdoc 补齐（默认两个指数）
    python tools/build_index_daily.py --source tdx --symbol sh000001  # 任意市场限定符号
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import pandas as pd
from config import BENCHMARK_INDEXES, get_tdx_vipdoc_path
from data.database import (
    get_connection, _ensure_tables,
    get_index_latest_date, insert_index_kline, resolve_index_symbol,
)
from data.tdx_reader import parse_day_file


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


def _fetch_index_full_from_tdx(market_sym: str):
    """从本地通达信 vipdoc 离线读取单指数全历史（index=date、含 OHLCV，升序）。

    路径按 **市场前缀 + 符号自身** 拼：``<vipdoc>/<mkt>/lday/<market_sym>.day``，
    其中 ``mkt = market_sym[:2]``。绝不经 ``data.tdx_reader.resolve_day_file()``——
    后者先过 ``is_target_stock`` 会把指数过滤掉，且对裸码会撞上同码个股。
    """
    vipdoc = get_tdx_vipdoc_path()
    if vipdoc is None:
        raise RuntimeError(
            "未找到通达信 vipdoc 目录：config.get_tdx_vipdoc_path() 返回 None"
        )
    sym = str(market_sym).strip().lower()
    mkt = sym[:2]
    if mkt not in ("sh", "sz", "bj") or len(sym) != 8 or not sym[2:].isdigit():
        raise ValueError(f"非法市场限定指数符号: {market_sym!r}（应形如 sh000300）")
    day_file = Path(vipdoc) / mkt / "lday" / f"{sym}.day"
    if not day_file.exists():
        raise FileNotFoundError(f"指数 .day 文件不存在: {day_file}")
    df = parse_day_file(day_file)
    if df is None or df.empty:
        raise RuntimeError(f"指数 .day 解析为空: {day_file}")
    # 健全性检查：2026-06-19 端午休市，通达信侧无该 K 线；一旦出现即说明读错了
    # 文件（多半读到某个个股或别的市场同码标的）。
    if pd.Timestamp("2026-06-19") in df.index:
        raise RuntimeError(
            f"{day_file} 含 2026-06-19（端午休市），疑似读错文件（非该指数 .day）"
        )
    return df


def _resolve_target_sym(code: str, source: str) -> str:
    """把 `--symbol` 入参解析为市场限定符号。

    * ``source == "tdx"`` 且入参已是市场限定（sh/sz/bj 开头）→ 原样采用，允许任意
      指数（不限于 BENCHMARK_INDEXES），如 ``sh000001``。
    * 其余情况走 ``resolve_index_symbol``：裸 6 位 / 中文名 / 注册表内市场限定；
      认不得就抛 ValueError，**绝不猜市场**。
    """
    c = str(code).strip()
    if source == "tdx" and c.lower().startswith(("sh", "sz", "bj")):
        return c.lower()
    return resolve_index_symbol(c)


def _sync_one(code: str, force: bool, source: str = "akshare") -> dict:
    """同步单个指数。返回摘要 dict。"""
    # code 可能是裸6位/市场限定/中文名，统一解析
    market_sym = _resolve_target_sym(code, source)
    name = None
    for _code, (_sym, _name) in BENCHMARK_INDEXES.items():
        if _sym == market_sym:
            name = _name
            break

    latest = get_index_latest_date(market_sym)
    if source == "tdx":
        df = _fetch_index_full_from_tdx(market_sym)
        db_source = "tdx"
    else:
        df = _fetch_index_full(market_sym)
        db_source = "akshare_index"

    if latest is not None and not force:
        cutoff = pd.Timestamp(latest)
        new_rows = df[df.index > cutoff]
    else:
        new_rows = df

    added = 0
    if not new_rows.empty:
        added = insert_index_kline(market_sym, new_rows, source=db_source)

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
    ap.add_argument("--source", choices=("akshare", "tdx"), default="akshare",
                    help="取数源：akshare=联网（默认，行为不变）；tdx=本地 vipdoc 离线")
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
            r = _sync_one(code, args.force, args.source)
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
