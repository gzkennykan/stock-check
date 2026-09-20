"""把 daily_kline 从「原始价」物化为「前复权价」（前复权改造第 4 步）。

为什么物化而不是读时计算
------------------------
全仓有约 40 处代码绕过 get_kline 直接写 SQL 查 daily_kline
（technicals/factors/patterns/signals/ml_factors/candlestick/chip_distribution…）。
若让 daily_kline 存原始价、只在 get_kline 里做复权，这 40 处仍会拿到裸价。
让 daily_kline 存的**就是前复权价**，全部读取点零改动即刻正确。

原始价不另存表：TDX .day 文件本身就是原始价且随时可读，
只有「某只股票发生新除权需要重算全历史」时才需要它（见 tools/refresh_qfq.py）。

公式
----
    qfq[d]        = raw[d] × adj[d] / adj[L]
    qfq_volume[d] = raw_volume[d] × adj[L] / adj[d]
    amount        不变（成交额守恒）

⚠️ 本脚本只在 daily_kline 仍是原始价时执行一次；重复执行会二次缩放。
   脚本会先做「是否已物化」探测并拒绝重复执行（可用 --force 绕过）。

用法
----
    python tools/materialize_qfq.py            # 转换
    python tools/materialize_qfq.py --dry-run  # 只校验，不写
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# 探测样本：这些股票在 2026-09 有真实送转除权，转换后跳空必须消失
PROBE = [
    ("300908", "2026-09-11", "2026-09-16"),   # 10转4.5，除权日 09-14
    ("301237", "2026-08-31", "2026-09-03"),   # 10转4.0，除权日 09-01
]


def max_gap(conn, symbol: str, d0: str, d1: str) -> float:
    d = conn.execute(
        "SELECT trade_date, close FROM daily_kline "
        "WHERE symbol = ? AND trade_date >= ? AND trade_date <= ? ORDER BY trade_date",
        [symbol, d0, d1],
    ).df()
    if len(d) < 2:
        return float("nan")
    c = d["close"].astype(float)
    return float((c / c.shift(1) - 1.0).abs().max() * 100)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--allow-mixed", action="store_true",
                    help="确知后果，允许对已含 source='qfq' 的库执行")
    args = ap.parse_args()

    from data.database import get_connection, _ensure_tables

    conn = get_connection()
    try:
        _ensure_tables(conn)

        n_k = conn.execute("SELECT count(*) FROM daily_kline").fetchone()[0]
        n_f = conn.execute("SELECT count(*) FROM adjust_factor").fetchone()[0]
        print(f"daily_kline {n_k:,} 行，adjust_factor {n_f:,} 行")
        if n_f == 0:
            print("✗ adjust_factor 为空，请先运行 tools/build_adj_factor.py")
            return 1

        print("\n=== 转换前：除权跳空（应远大于 10%）===")
        before = {}
        for sym, d0, d1 in PROBE:
            g = max_gap(conn, sym, d0, d1)
            before[sym] = g
            print(f"  {sym} {d0}~{d1} 最大单日波动 = {g:.2f}%")

        # 已物化探测：若 300908 的 09-14 跳空已消失（<10%），说明库内已是前复权
        if not args.force and all(g < 10 for g in before.values() if g == g):
            print("\n⚠️ 探测显示除权跳空已消失 —— daily_kline 似乎已是前复权价。"
                  "\n   拒绝重复执行（重复会二次缩放）。确认要强制请用 --force。")
            return 1

        if args.dry_run:
            print("\n[dry-run] 未写库。")
            return 0

        # 🔴 混源闸门（放在 dry-run 之后是有意的：dry-run 不写库，必须放行，
        #    否则 python -m data.qfq_pipeline --dry-run 自检会在第③步误报失败）：
        #    daily_kline 里 source='qfq' 的行**已是前复权价**，若本次 UPDATE 再乘一次
        #    ratio 就是二次缩放、静默报废。--force 只绕过上面的「已物化探测」，不解决
        #    混源，故必须在真正写库前独立拦一道。
        n_mixed = conn.execute(
            "SELECT count(*) FROM daily_kline WHERE source = 'qfq'").fetchone()[0]
        if n_mixed and not args.allow_mixed:
            print(f"✗ daily_kline 中有 {n_mixed:,} 行 source='qfq'（已是前复权价）。"
                  "\n  直接重跑会对这些行**二次缩放**，静默报废它们。"
                  "\n  正确做法：先跑 tools/rebuild_kline_from_tdx.py（把全行重灌为原始价、"
                  "\n  source 回到 tdx），再跑本脚本；或直接 python -m data.qfq_pipeline。"
                  "\n  确知后果仍要执行请加 --allow-mixed。")
            return 1

        print("\n物化中 …")
        conn.execute("BEGIN")
        try:
            conn.execute("""
                UPDATE daily_kline
                SET open   = s.ratio * daily_kline.open,
                    high   = s.ratio * daily_kline.high,
                    low    = s.ratio * daily_kline.low,
                    close  = s.ratio * daily_kline.close,
                    volume = CASE WHEN s.ratio > 0
                                  THEN daily_kline.volume / s.ratio
                                  ELSE daily_kline.volume END
                FROM (
                    SELECT k.symbol      AS symbol,
                           k.trade_date  AS trade_date,
                           COALESCE(f.factor, 1.0) / COALESCE(l.adj_l, 1.0) AS ratio
                    FROM daily_kline k
                    LEFT JOIN adjust_factor f
                           ON f.symbol = k.symbol AND f.trade_date = k.trade_date
                    LEFT JOIN (
                        SELECT symbol, max_by(factor, trade_date) AS adj_l
                        FROM adjust_factor GROUP BY symbol
                    ) l ON l.symbol = k.symbol
                ) AS s
                WHERE daily_kline.symbol = s.symbol
                  AND daily_kline.trade_date = s.trade_date
            """)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

        print("\n=== 转换后：除权跳空（应 < 10%，即真实涨跌）===")
        for sym, d0, d1 in PROBE:
            g = max_gap(conn, sym, d0, d1)
            print(f"  {sym} {d0}~{d1} 最大单日波动 = {g:.2f}%  "
                  f"({'✓ 跳空已消除' if g < 10 else '✗ 仍有跳空'})")

        print("\n=== 抽查：前复权价应低于原始价（除权前）===")
        for sym, dt in (("600519", "2021-08-02"), ("000001", "2021-08-02"),
                        ("300908", "2026-09-11")):
            r = conn.execute(
                "SELECT close, volume FROM daily_kline WHERE symbol=? AND trade_date=?",
                [sym, dt]).fetchone()
            print(f"  {sym} @{dt}: close={r[0]:.4f}  volume={r[1]:,.0f}")

        # 最新交易日应等于原始价（前复权以最新为锚）
        print("\n=== 锚点校验：最新交易日收盘应 = TDX 原始收盘 ===")
        from data.tdx_reader import parse_day_file
        vip = Path(r"C:\zd_zxzq_gm\vipdoc")
        for sym, mkt in (("600519", "sh"), ("000001", "sz"), ("300908", "sz")):
            p = vip / mkt / "lday" / f"{mkt}{sym}.day"
            if not p.exists():
                continue
            raw = parse_day_file(p)
            last = raw.index.max().date()
            rc = float(raw.loc[raw.index.max(), "close"])
            db = conn.execute(
                "SELECT close FROM daily_kline WHERE symbol=? AND trade_date=?",
                [sym, last]).fetchone()
            ok = db and abs(float(db[0]) - rc) < 0.02
            print(f"  {sym} @{last}: 原始={rc:.4f}  库内={float(db[0]):.4f}  "
                  f"{'✓' if ok else '✗'}")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
