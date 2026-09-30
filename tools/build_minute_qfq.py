# -*- coding: utf-8 -*-
"""
分钟线前复权：把日线库的 adjust_factor 接到 minute.duckdb 上。

复权公式（与 tools/materialize_qfq.py 完全一致，勿自行发明）：
    qfq_price[d]  = raw_price[d]  × adj[d] / adj[L]
    qfq_volume[d] = raw_volume[d] × adj[L] / adj[d]
其中 adj[d] 为该日后复权累积因子，adj[L] 为该股最新因子（max_by(factor, trade_date)）。

🔴 两个必须处理的坑：
1. **代码歧义**：sh000001 是上证指数、sz000001 是平安银行，6 位代码完全相同。
   `stock_info.market` 实测全为 None 不可用 → 本模块按代码前缀判定市场，
   复权因子只按 (symbol, market) 精确匹配，指数匹配不到因子即保持原价（本就不该复权）。
2. **只搬需要的因子**：adjust_factor 有 612 万行，但我们只要
   ① 窗口内每天的因子 ② 每只股票的最新因子 → 合计约 37 万行，避免分钟库无谓膨胀。

用法:
    python tools/build_minute_qfq.py
    python tools/build_minute_qfq.py --dry-run
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DEFAULT_DAILY_DB = ROOT / "data_cache" / "stock_system.duckdb"
DEFAULT_MIN_DB = ROOT / "data_cache" / "minute.duckdb"

_SH_PREFIX = ("600", "601", "603", "605", "688", "689")
_SZ_PREFIX = ("000", "001", "002", "003", "300", "301")
_BJ_PREFIX = ("43", "83", "87", "88", "92")


def market_of(symbol: str) -> str:
    """按代码前缀判定市场（stock_info.market 实测为 NULL，不可用）。"""
    s = str(symbol).zfill(6)
    if s[:3] in _SH_PREFIX:
        return "sh"
    if s[:3] in _SZ_PREFIX:
        return "sz"
    # A股已在上一步处理完。以下是非个股（B股/ETF/基金/指数/可转债）——
    # adjust_factor 不含这些品种，此处只求判定「自洽」：它们匹配不到因子即保持原价。
    # ⚠️ 切勿让这部分规则影射到 A 股代码上，否则会造成错误匹配。
    if s[:3] == "900":
        return "sh"          # 沪 B
    if s[:3] == "200":
        return "sz"          # 深 B
    if s[0] == "5":
        return "sh"          # 沪 基金/ETF
    if s[0] == "1":
        return "sz"          # 深 ETF(15/16/18) 与可转债(12)
    if s[:2] in _BJ_PREFIX:
        return "bj"
    if s[0] == "6":
        return "sh"
    if s[0] in ("0", "3"):
        return "sz"
    return "sh"


VIEW_SQL = """
CREATE OR REPLACE VIEW min_kline_qfq AS
SELECT
    k.symbol,
    k.market,
    k.period,
    k.ts,
    k.trade_date,
    k.open   * COALESCE(f.factor, 1.0) / COALESCE(l.factor, 1.0) AS open,
    k.high   * COALESCE(f.factor, 1.0) / COALESCE(l.factor, 1.0) AS high,
    k.low    * COALESCE(f.factor, 1.0) / COALESCE(l.factor, 1.0) AS low,
    k.close  * COALESCE(f.factor, 1.0) / COALESCE(l.factor, 1.0) AS close,
    k.volume * COALESCE(l.factor, 1.0) / COALESCE(f.factor, 1.0) AS volume,
    k.amount AS amount,
    COALESCE(f.factor, 1.0) / COALESCE(l.factor, 1.0) AS qfq_ratio,
    (f.factor IS NOT NULL) AS adjusted
FROM min_kline k
LEFT JOIN adj_daily  f ON f.symbol = k.symbol AND f.market = k.market
                      AND f.trade_date = k.trade_date
LEFT JOIN adj_latest l ON l.symbol = k.symbol AND l.market = k.market;
"""


def build(daily_db: Path, min_db: Path, dry_run: bool = False) -> int:
    import duckdb

    dcon = duckdb.connect(str(daily_db), read_only=True)
    mcon = duckdb.connect(str(min_db))

    # 分钟库实际覆盖的日期窗口
    lo, hi = mcon.execute(
        "SELECT min(trade_date), max(trade_date) FROM min_kline").fetchone()
    print(f"分钟库日期窗口: {lo} ~ {hi}")

    # ① 最新因子（全历史 max_by）
    rows = dcon.execute("""
        SELECT symbol, max_by(factor, trade_date) AS factor
        FROM adjust_factor GROUP BY symbol
    """).fetchall()
    latest = [(s, market_of(s), f) for s, f in rows]
    print(f"最新因子：{len(latest):,} 只")

    # ② 窗口内每日因子
    drows = dcon.execute("""
        SELECT symbol, trade_date, factor FROM adjust_factor
        WHERE trade_date BETWEEN ? AND ?
    """, [lo, hi]).fetchall()
    daily = [(s, market_of(s), d, f) for s, d, f in drows]
    print(f"窗口内因子：{len(daily):,} 行")

    if dry_run:
        print("\n[dry-run] 不写库。样例：")
        for r in latest[:3]:
            print("  latest", r)
        for r in daily[:3]:
            print("  daily ", r)
        dcon.close(); mcon.close()
        return 0

    mcon.execute("DROP TABLE IF EXISTS adj_latest")
    mcon.execute("DROP TABLE IF EXISTS adj_daily")
    mcon.execute("""CREATE TABLE adj_latest (
        symbol VARCHAR, market VARCHAR, factor DOUBLE,
        PRIMARY KEY (symbol, market))""")
    mcon.execute("""CREATE TABLE adj_daily (
        symbol VARCHAR, market VARCHAR, trade_date DATE, factor DOUBLE,
        PRIMARY KEY (symbol, market, trade_date))""")
    mcon.executemany("INSERT INTO adj_latest VALUES (?,?,?)", latest)
    mcon.executemany("INSERT INTO adj_daily VALUES (?,?,?,?)", daily)
    mcon.execute(VIEW_SQL)
    mcon.commit()

    n = mcon.execute("SELECT count(*) FROM min_kline").fetchone()[0]
    na = mcon.execute("SELECT count(*) FROM min_kline_qfq WHERE adjusted").fetchone()[0]
    print(f"\n已写入 adj_latest / adj_daily，并创建视图 min_kline_qfq")
    print(f"分钟线总行数 {n:,}，其中成功匹配复权因子 {na:,} 行 ({na/n:.1%})")

    # ── 交叉验证：拿日线库（已是前复权）对账 ──
    print("\n=== 交叉验证：分钟线前复权后聚合到日线，对比 daily_kline ===")
    mcon.execute(f"ATTACH '{daily_db}' AS d (READ_ONLY)")
    check = mcon.execute("""
        WITH m AS (
            SELECT k.market, k.symbol, k.trade_date,
                   arg_max(q.close, k.ts) AS min_close
            FROM min_kline_qfq q
            JOIN min_kline k ON k.symbol=q.symbol AND k.market=q.market
                            AND k.period=q.period AND k.ts=q.ts
            WHERE k.period='5m' AND q.adjusted
            GROUP BY k.market, k.symbol, k.trade_date
        )
        SELECT m.symbol, m.trade_date,
               round(m.min_close,4) AS minute_qfq,
               round(dk.close,4)    AS daily_qfq,
               round(abs(m.min_close - dk.close)/dk.close, 6) AS rel_err
        FROM m
        JOIN d.main.daily_kline dk
          ON dk.symbol = m.symbol AND dk.trade_date = m.trade_date
        WHERE m.symbol IN (
            SELECT DISTINCT symbol FROM d.main.xdxr_event
            WHERE ex_date BETWEEN ? AND ? LIMIT 200
        )
          AND m.trade_date = ?
        ORDER BY rel_err DESC
        LIMIT 10
    """, [lo, hi, hi]).fetchdf()
    print(check.to_string())

    ok = mcon.execute("""
        WITH m AS (
            SELECT k.market, k.symbol, k.trade_date, arg_max(q.close, k.ts) AS mc
            FROM min_kline_qfq q
            JOIN min_kline k ON k.symbol=q.symbol AND k.market=q.market
                            AND k.period=q.period AND k.ts=q.ts
            WHERE k.period='5m' AND q.adjusted AND k.trade_date = ?
            GROUP BY k.market, k.symbol, k.trade_date
        )
        SELECT count(*) AS n,
               sum(CASE WHEN abs(m.mc - dk.close)/dk.close < 0.002 THEN 1 ELSE 0 END) AS within_02pct
        FROM m JOIN d.main.daily_kline dk
          ON dk.symbol=m.symbol AND dk.trade_date=m.trade_date
    """, [hi]).fetchone()
    if ok and ok[0]:
        print(f"\n最新交易日全样本：{ok[0]:,} 只，与日线前复权价误差<0.2% 的有 "
              f"{ok[1]:,} 只 ({ok[1]/ok[0]:.1%})")

    mcon.close(); dcon.close()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="分钟线前复权（接 adjust_factor）")
    ap.add_argument("--daily-db", default=str(DEFAULT_DAILY_DB))
    ap.add_argument("--db", default=str(DEFAULT_MIN_DB), help="分钟库路径")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    return build(Path(a.daily_db), Path(a.db), a.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
