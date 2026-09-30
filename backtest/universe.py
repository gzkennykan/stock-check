# -*- coding: utf-8 -*-
"""
可交易标的池（universe）筛选。

为什么必须单独一层
------------------
分钟库 min_kline 里不只有 A 股个股，还混着：
  - 指数（sh000001 上证指数、sh881xxx 行业指数、sz399xxx 深证系列）
  - ETF / 场外基金（sh51xxxx、sz15xxxx/16xxxx/18xxxx）
  - 可转债（sz12xxxx）
  - B 股（sh900xxx、sz200xxx）

这些品种**不在 adjust_factor 里**（没有复权因子）、**不适用 10%/20% 涨跌停**，
把它们混进个股回测会直接污染统计：指数点位被当成股价、ETF 的 1 元净值被当成
低价股、可转债的 T+0 规则被当成 T+1。

因此：凡是做 A 股个股回测，样本必须先过这一层。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import duckdb  # noqa: E402

__all__ = ["A_SHARE_PREFIX", "is_a_share", "load_universe", "load_names"]

# 沪深京 A 股个股代码前缀（按 market 分组）
A_SHARE_PREFIX: dict[str, tuple[str, ...]] = {
    # 沪市：主板 600/601/603/605，科创板 688/689
    "sh": ("600", "601", "603", "605", "688", "689"),
    # 深市：主板 000/001/002/003，创业板 300/301
    "sz": ("000", "001", "002", "003", "300", "301"),
    # 北交所：43/83/87/88/92
    "bj": ("43", "83", "87", "88", "92"),
}

_ALL_PREFIXES = {p for ps in A_SHARE_PREFIX.values() for p in ps}


def is_a_share(market: str, symbol: str) -> bool:
    """是否为 A 股个股（沪深京三市）。

    ⚠️ 必须同时看 market 和 symbol：6 位代码跨市场重复
       （sh000001=上证指数 vs sz000001=平安银行）。
    """
    s = str(symbol).zfill(6)
    ps = A_SHARE_PREFIX.get(str(market), ())
    # 北交所前缀是 2 位，沪深是 3 位
    return any(s.startswith(p) for p in ps)


def _build_conds() -> str:
    """拼出 A 股个股的筛选条件（避免 f-string 嵌套引号）。"""
    parts = []
    for m, ps in A_SHARE_PREFIX.items():
        inner = " OR ".join("symbol LIKE '" + p + "%'" for p in ps)
        parts.append("(market = '" + m + "' AND (" + inner + "))")
    return " OR ".join(parts)


_CONDS = _build_conds()


def load_universe(con: duckdb.DuckDBPyConnection, period: str = "5m",
                  exclude_st: bool = True, exclude_retire: bool = True,
                  min_avg_amount: float = 0.0,
                  names: dict | None = None,
                  verbose: bool = False) -> list[tuple[str, str]]:
    """返回可交易的 (market, symbol) 列表。

    exclude_st:     剔除 ST / *ST（5% 涨跌幅、流动性差、退市风险）
    exclude_retire: 剔除名称含「退」的退市整理期股票
    min_avg_amount: 日均成交额下限（元）。0 = 不过滤。
                    「信号推送 + 手动下单」模式下建议 >= 2e7（2000 万），
                    否则 0.1% 滑点假设不成立，实际根本买不到量。
    names:          symbol -> name 映射，用于 ST/退市判定
    """
    q = f"""
        SELECT market, symbol FROM (
            SELECT DISTINCT market, symbol FROM min_kline
            WHERE period = ? AND ( {_CONDS} )
        )
    """
    try:
        pairs = con.execute(q, [period]).fetchall()
    except Exception:
        pairs = con.execute(
            f"SELECT DISTINCT market, symbol FROM min_kline WHERE period = ? "
            f"AND ( {_CONDS} )", [period]).fetchall()

    # ⚠️ 必须排序：DuckDB 的 DISTINCT 输出顺序不保证稳定，
    #    不排序会导致同一 --seed 每次抽到不同的股票，结果无法复现。
    before = len(pairs)
    pairs = sorted(set((str(m), str(s)) for m, s in pairs if is_a_share(m, s)))

    dropped = {"st": 0, "retire": 0}
    if (exclude_st or exclude_retire) and names:
        keep = []
        for m, s in pairs:
            n = str(names.get(s, "") or "")
            u = n.upper().replace(" ", "")
            if exclude_st and "ST" in u:
                dropped["st"] += 1
                continue
            if exclude_retire and "退" in n:
                dropped["retire"] += 1
                continue
            keep.append((m, s))
        pairs = keep

    if min_avg_amount > 0:
        # 日均成交额 = 区间总成交额 / 交易日数
        liq = con.execute(f"""
            SELECT market, symbol,
                   SUM(amount) / NULLIF(COUNT(DISTINCT trade_date), 0) AS avg_amt
            FROM min_kline
            WHERE period = ? AND ( {_CONDS} )
            GROUP BY 1, 2
        """, [period]).fetchall()
        ok = {(m, s) for m, s, v in liq if v is not None and float(v) >= min_avg_amount}
        pairs = [p for p in pairs if p in ok]

    if verbose:
        print(f"  universe: A股个股 {before} → 过滤后 {len(pairs)} "
              f"(ST -{dropped['st']}, 退市 -{dropped['retire']}"
              f"{f', 成交额<{min_avg_amount:,.0f} 剔除' if min_avg_amount > 0 else ''})")
    return pairs


def load_names(daily_db: Path | str) -> dict:
    """从日线库取 symbol -> name（用于 ST / 退市判定）。"""
    out: dict = {}
    try:
        c = duckdb.connect(str(daily_db), read_only=True)
        for s, n in c.execute("SELECT symbol, name FROM stock_info").fetchall():
            out[str(s).zfill(6)] = n
        c.close()
    except Exception as e:  # 拿不到名称不该让回测挂掉
        print(f"[warn] 无法读取 stock_info（ST 判定失效）: {e}")
    return out


if __name__ == "__main__":
    db = ROOT / "data_cache" / "minute.duckdb"
    con = duckdb.connect(str(db), read_only=True)
    nm = load_names(ROOT / "data_cache" / "stock_system.duckdb")
    print("名称映射:", len(nm))
    print("全部 A 股:", len(load_universe(con, verbose=True, names=nm)))
    print("剔除ST/退市+日均2000万:",
          len(load_universe(con, names=nm, min_avg_amount=2e7, verbose=True)))
    con.close()
