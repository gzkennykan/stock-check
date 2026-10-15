# -*- coding: utf-8 -*-
"""
日线标的池与数据加载（供 run_daily_backtest / sweep_daily_params 共用）。

价格口径提醒
------------
daily_kline 里**全部是前复权价**（materialize_qfq.py 已物化）。
`source` 字段只表示导入来源（tdx / qfq / akshare），**与价格口径无关** ——
实测茅台 2021-08-02：TDX 原始 1755.00 vs 库内 1516.82（比值 0.864）。
按 source 过滤会误删 90% 的数据。
"""
from __future__ import annotations

import time

__all__ = ["PREFIX_SH", "PREFIX_SZ", "PREFIX_BJ", "UNIVERSE_COND",
           "load_names", "load_book"]


PREFIX_SH = ("600", "601", "603", "605", "688", "689")
PREFIX_SZ = ("000", "001", "002", "003", "300", "301")
PREFIX_BJ = ("43", "83", "87", "88", "92")


def _cond(prefixes, alias: str = "k") -> str:
    return " OR ".join(f"{alias}.symbol LIKE '" + p + "%'" for p in prefixes)


UNIVERSE_COND = "(" + " OR ".join([
    "(" + _cond(PREFIX_SH) + ")",
    "(" + _cond(PREFIX_SZ) + ")",
    "(" + _cond(PREFIX_BJ) + ")",
]) + ")"


def load_names(con) -> dict:
    """symbol -> name（用于 ST 判定与涨跌停档位）。"""
    out = {}
    try:
        for s, n in con.execute("SELECT symbol, name FROM stock_info").fetchall():
            out[str(s).zfill(6)] = n
    except Exception as e:
        print(f"[warn] stock_info 读取失败（ST 判定失效）: {e}")
    return out


def load_book(con, min_avg_amount: float = 2e7, exclude_st: bool = True,
              names: dict | None = None, min_days: int = 120,
              verbose: bool = True, exclude_retire: bool = True) -> dict:
    """一次性载入全部 A 股日线，返回 {symbol: DataFrame}。

    DataFrame 含 trade_date / open / high / low / close / volume / factor
    （open..volume 为前复权价，factor 为复权因子）

    exclude_st:     剔除名称含 "ST" 的股票（ST / *ST）。2026-10-15 起可按需放回：
                    ``tools/walk_forward_portfolio.py --include-st``。
    exclude_retire: 剔除名称含「退」的退市整理期股票。**独立开关**，默认恒开。
                    🔴 2026-10-15 用户裁定：ST/*ST 可进入计算范围，但「名字含退」
                    与「已摘牌」一律不理会 ⇒ 两者必须是分开的开关，不能共用一个掩码。
                    （已摘牌股无 A 股行情数据，不在此处过滤 —— 库里天然没有。）

    min_avg_amount: 用**最近 60 个交易日**的「成交量×收盘价」近似成交额做门槛。
        注意 amount 列在 akshare 源里为 NaN，故用 volume×close；
        由于 qfq_volume × qfq_close == raw_volume × raw_close（复权因子抵消），
        这个近似其实是精确的。
    """
    t0 = time.time()
    if verbose:
        print("载入日线 …")
    df = con.execute(f"""
        SELECT k.symbol        AS symbol,
               k.trade_date    AS trade_date,
               k.open          AS open,
               k.high          AS high,
               k.low           AS low,
               k.close         AS close,
               k.volume        AS volume,
               COALESCE(f.factor, 1.0) AS factor
        FROM daily_kline k
        LEFT JOIN adjust_factor f
               ON f.symbol = k.symbol AND f.trade_date = k.trade_date
        WHERE {UNIVERSE_COND}
        ORDER BY k.symbol, k.trade_date
    """).fetchdf()
    if verbose:
        print(f"  原始 {len(df):,} 行 / {df['symbol'].nunique()} 只，"
              f"耗时 {time.time()-t0:.0f}s")

    # 复权因子缺失处按前值填充（两次除权之间因子保持不变）
    df["factor"] = df.groupby("symbol")["factor"].ffill().fillna(1.0)

    if (exclude_st or exclude_retire) and names:
        # 一次性算完整掩码：分两次用布尔 Series 会因索引重排触发 reindex 警告。
        # 🔴 2026-10-15 拆分开关：原先 ST 与「退」合并成一条掩码，导致「想放回 ST
        #    就必然连带放回退市整理期股」。现改为两个独立条件。
        nm = df["symbol"].map(names).astype(str)
        u = nm.str.upper().str.replace(" ", "", regex=False)
        keep = None
        if exclude_st:
            keep = ~u.str.contains("ST", na=False)
        if exclude_retire:
            k = ~nm.str.contains("退", na=False)
            keep = k if keep is None else (keep & k)
        if keep is not None:
            df = df.loc[keep.to_numpy()]

    if min_avg_amount > 0:
        last = df.groupby("symbol").tail(60)
        grp = last.groupby("symbol")
        amt = grp["volume"].mean() * grp["close"].mean()
        ok = set(amt[amt >= min_avg_amount].index)
        df = df[df["symbol"].isin(ok)]

    book = {}
    for sym, g in df.groupby("symbol", sort=True):
        if len(g) >= min_days:            # 至少 min_days 才够算 MA20 / 5 日均量
            book[str(sym)] = g.reset_index(drop=True)
    if verbose:
        print(f"  过滤后 {len(df):,} 行 / {df['symbol'].nunique()} 只 → "
              f"可用 {len(book)} 只（>={min_days} 日），总耗时 {time.time()-t0:.0f}s")
    return book
