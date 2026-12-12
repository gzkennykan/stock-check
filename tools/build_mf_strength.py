"""重建 ``mf_strength_daily``（主力资金强度预计算窄表）。

用法::

    python -m tools.build_mf_strength            # 全量重建
    python -m tools.build_mf_strength --dry-run  # 只算不写

为什么单独一张表
----------------
``daily_picks --mf`` 需要「当日全市场 mf_strength 分位」。若每次现算，都要对
``daily_kline``（600 万行）做 ``WHERE trade_date IN (5 天)``；2026-11-24 当时本项目的
连接还禁用了 ``filter_pushdown``，该条件无法跳过行组，退化为全表扫描 —— 单次数十秒，
与已驻留的 panel 叠加后直接 OOM（实测）。

⚠️ 该止血开关**已于 2026-11-24 移除**（见 ``data/database.py::get_connection``），
全表扫的诱因不复存在；但预计算仍有价值：口径固定、可复核、查询面小。

预计算成 59 万行窄表后，``daily_picks`` 查一天只需扫 5,222 行（实测 8~17ms）。

🔴 性能细节：**计算阶段用只读连接**。只读连接不走应用单例，避免与正在运行的
Streamlit 争同一个写连接；JOIN 也能正常下推。
"""
from __future__ import annotations

import argparse
import sys
import time

import duckdb
import pandas as pd

from data.database import DB_PATH

WINDOW = 5


def build(window: int = WINDOW, dry_run: bool = False, verbose: bool = True,
          db_path: str | None = None) -> int:
    """重算并覆盖写入 ``mf_strength_daily``，返回写入行数。

    :param db_path: 目标库路径；``None`` 时用 ``data.database.DB_PATH``（生产库）。
        调用方若自带 ``--db``（如 backfill_fund_flow_tx），必须把同一路径传进来，
        否则会「写 A 库、算 B 库」。
    """
    t0 = time.time()
    target = str(db_path) if db_path else str(DB_PATH)

    # 1) 只读连接取原始数据（不与应用单例争写连接）
    ro = duckdb.connect(target, read_only=True)
    flow = ro.execute(
        """SELECT t.symbol, t.trade_date, t.main_net, k.amount
           FROM fund_flow_daily_tx t
           JOIN daily_kline k
             ON t.symbol = k.symbol AND t.trade_date = k.trade_date
           WHERE t.main_net IS NOT NULL AND k.amount > 0
           ORDER BY t.symbol, t.trade_date"""
    ).df()
    ro.close()
    if verbose:
        print(f"[1/3] 原始资金流 {len(flow):,} 行  {time.time()-t0:.1f}s", flush=True)

    if flow.empty:
        if verbose:
            print("[abort] fund_flow_daily_tx 为空，先跑 backfill_fund_flow_tx")
        return 0

    # 2) 滚动累计比值
    flow["trade_date"] = pd.to_datetime(flow["trade_date"])
    g = flow.groupby("symbol", group_keys=False)
    flow["net_n"] = g["main_net"].transform(
        lambda s: s.rolling(window, min_periods=window).sum())
    flow["amt_n"] = g["amount"].transform(
        lambda s: s.rolling(window, min_periods=window).sum())
    flow["mf_strength"] = flow.net_n / flow.amt_n
    out = flow.dropna(subset=["mf_strength"])[
        ["trade_date", "symbol", "mf_strength", "amount"]]
    if verbose:
        print(f"[2/3] 可算 {len(out):,} 行 / {out.trade_date.nunique()} 日  "
              f"{time.time()-t0:.1f}s", flush=True)

    if dry_run:
        if verbose:
            print(f"[3/3] dry-run：未写入。示例\n{out.head(3).to_string(index=False)}")
        return len(out)

    # 3) 写入
    rw = duckdb.connect(target, read_only=False)
    try:
        rw.execute("""
            CREATE TABLE IF NOT EXISTS mf_strength_daily (
                trade_date  DATE        NOT NULL,
                symbol      VARCHAR(10) NOT NULL,
                mf_strength DOUBLE,
                amount      DOUBLE,
                PRIMARY KEY (trade_date, symbol)
            )
        """)
        rw.execute("DELETE FROM mf_strength_daily")
        rw.register("_mf_df", out)
        rw.execute("""INSERT INTO mf_strength_daily
                      SELECT trade_date, symbol, mf_strength, amount FROM _mf_df""")
        rw.unregister("_mf_df")
        n = rw.execute("SELECT COUNT(*) FROM mf_strength_daily").fetchone()[0]
        rw.execute("CHECKPOINT")
    finally:
        rw.close()

    if verbose:
        print(f"[3/3] 写入 {n:,} 行  {time.time()-t0:.1f}s")
    return n


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="重建 mf_strength_daily")
    ap.add_argument("--window", type=int, default=WINDOW, help=f"累计窗口（默认 {WINDOW}）")
    ap.add_argument("--dry-run", action="store_true", help="只计算不写库")
    a = ap.parse_args(argv)
    build(window=a.window, dry_run=a.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
