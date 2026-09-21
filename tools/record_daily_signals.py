"""Record daily stock-selection signals into signal_records for post-validation.

Why this script exists
----------------------
The "signal post-validation" tab (tabs/tab_signal_validation.py) was always empty
because nobody ever clicked the "record signal" button: signal_records had 0 rows.
As a result the three scoring systems (win-rate / multi-factor composite /
LightGBM) were never validated against any real forward data.

This script is the missing daily step. It is wired into sync_daily.bat so that
every sync run also records the day's selection, and the closed loop
(record -> T+N forward return -> benchmark excess) finally has data to chew on.

Why record BOTH a top group AND a bottom group
-----------------------------------------------
Recording only the "winners" (factor_top) gives us no control group: we could
never tell "stock-picking skill" apart from "market beta". With both factor_top
and factor_bottom, and the just-fixed benchmark chain (index_daily +
get_index_kline), we can now compute a true excess return and selection alpha:
if top genuinely beats bottom after subtracting the benchmark, the scoring system
has signal; if not, it is just beta (or noise).

Behavior
--------
- source="factor_top"   : the top `top_n` by composite score
- source="factor_bottom": the bottom `top_n` by composite score (control group)
- Signal price is the stock's forward-adjusted (qfq) close on signal_date, pulled
  from daily_kline -- the same price basis used by signal_tracker's forward return,
  so the recorded signal_price is consistent with the validation math.
- Idempotent AND a full replace: rows this script previously wrote for the same
  (signal_date, source) are deleted first, so the recorded group is exactly today's
  top_n / bottom_n -- never an ever-growing union across runs. The primary key
  (signal_date, symbol, source) + INSERT OR REPLACE alone only prevents exact
  duplicates; it cannot evict members pushed out of the window when refresh_qfq
  slightly revised history prices (observed: factor_bottom drifted to 101 rows).

Usage
-----
    python tools/record_daily_signals.py [--signal-date YYYY-MM-DD] [--top-n 100]

--signal-date defaults to the latest trading date INSIDE the database
(get_latest_trading_date), never the calendar today, so a re-run next morning
still records the last real trading day rather than a possibly-empty today.

Stdout is ASCII-only on purpose: sync_daily.bat redirects this section's output
into the daily log, and the :SYNC section must stay ASCII-only.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from data.database import (
    get_connection,
    get_latest_trading_date,
    get_stock_name_map,
)
from data.factors import compute_composite_ranking
from data.signal_tracker import record_signals


def _fetch_close_on(signal_date: str) -> dict[str, float]:
    """Map symbol -> qfq close on signal_date (from daily_kline)."""
    conn = get_connection()
    try:
        df = conn.sql(
            "SELECT symbol, close FROM daily_kline WHERE trade_date = ?",
            params=[signal_date],
        ).df()
    finally:
        conn.close()
    out: dict[str, float] = {}
    for s, c in zip(df["symbol"], df["close"]):
        out[str(s).strip()] = float(c)
    return out


def _build_records(sub: pd.DataFrame, name_map: dict, close_map: dict) -> pd.DataFrame:
    """Build a self-consistent record DataFrame with code/name/price/score columns.

    Symbols without a qfq close on signal_date are dropped so that the recorded
    signal_price is never null (a null price would make forward-return validation
    meaningless). Dropping is deterministic, so idempotency is preserved.
    """
    rows = []
    for _, r in sub.iterrows():
        code = str(r["symbol"]).strip().zfill(6)
        price = close_map.get(code)
        if price is None or (isinstance(price, float) and pd.isna(price)):
            continue
        rows.append({
            "code": code,
            "name": name_map.get(code, ""),
            "price": float(price),
            "score": float(r["composite"]),
        })
    return pd.DataFrame(rows, columns=["code", "name", "price", "score"])


SOURCES = ("factor_top", "factor_bottom")


def _clear_previous(signal_date: str, sources: tuple[str, ...] = SOURCES) -> int:
    """删除该日期该来源的旧记录，返回删除行数。

    为什么必须删：主键 ``(signal_date, symbol, source)`` + ``INSERT OR REPLACE``
    只保证「同一条不重复」，**不会删除已被挤出的旧成员**。而 ``daily_kline`` 存的是
    前复权价，``refresh_qfq`` 每轮重算会微调历史价 → 因子微变 → 排名尾部微移 →
    上轮的第 100 名被挤到第 101，却仍留在表里。实测 2026-09-21 的 ``factor_bottom``
    因此涨到 101 行（多出 ``603876``，已不在当前 bottom100 内）。

    不清掉的话，闭环统计里的「top100 / bottom100」会随运行次数慢慢漂移，
    使 top vs bottom 的对比失真 —— 而「跑多次结果一致」正是本脚本的契约。

    只删本脚本自己的两个 source，不影响 UI 按钮写入的其它来源。
    """
    conn = get_connection()
    try:
        ph = ",".join(["?"] * len(sources))
        sql = (f"SELECT COUNT(*) FROM signal_records "
               f"WHERE signal_date = ? AND source IN ({ph})")
        n = conn.execute(sql, [signal_date, *sources]).fetchone()[0]
        if n:
            conn.execute(
                f"DELETE FROM signal_records WHERE signal_date = ? AND source IN ({ph})",
                [signal_date, *sources],
            )
        return int(n)
    finally:
        conn.close()


def run(signal_date: str | None = None, top_n: int = 100) -> int:
    if signal_date is None:
        signal_date = get_latest_trading_date()
    if not signal_date:
        print("[signals] ERROR: cannot determine signal_date "
              "(get_latest_trading_date returned empty)")
        return 2

    try:
        rank = compute_composite_ranking(end_date=signal_date)
    except Exception as exc:  # surface the real reason, never pass silently
        print(f"[signals] ERROR: compute_composite_ranking failed for "
              f"{signal_date}: {exc!r}")
        return 2

    if rank is None or rank.empty:
        print(f"[signals] ERROR: compute_composite_ranking returned empty for "
              f"{signal_date} (no factor data?)")
        return 2
    if "symbol" not in rank.columns or "composite" not in rank.columns:
        print("[signals] ERROR: compute_composite_ranking missing "
              "symbol/composite columns")
        return 2

    close_map = _fetch_close_on(signal_date)
    if not close_map:
        print(f"[signals] ERROR: daily_kline has no close rows for {signal_date}")
        return 2

    name_map = get_stock_name_map()
    ordered = rank.sort_values("composite", ascending=False).reset_index(drop=True)
    top = ordered.head(top_n)
    # bottom = the lowest-composite `top_n` (control group)
    bottom = ordered.tail(top_n).sort_values("composite", ascending=True)

    top_df = _build_records(top, name_map, close_map)
    bottom_df = _build_records(bottom, name_map, close_map)

    if top_df.empty and bottom_df.empty:
        print(f"[signals] ERROR: no symbols had a qfq close on {signal_date}; "
              f"nothing to record")
        return 2

    # 先清掉本脚本上轮留下的同日期同来源记录，使其成为「完整替换」而非增量合并
    # （否则被挤出 top_n/bottom_n 的旧成员会永久留存，见 _clear_previous 注释）
    cleared = _clear_previous(signal_date)

    n_top = record_signals(top_df, source="factor_top",
                           signal_date=signal_date, score_col="score")
    n_bottom = record_signals(bottom_df, source="factor_bottom",
                              signal_date=signal_date, score_col="score")
    inserted = n_top + n_bottom

    conn = get_connection()
    try:
        total = conn.sql(
            "SELECT COUNT(*) n FROM signal_records WHERE signal_date = ?",
            params=[signal_date],
        ).fetchone()[0]
    finally:
        conn.close()

    print(f"[signals] date={signal_date} top={n_top} bottom={n_bottom} "
          f"cleared={cleared} inserted={inserted} total={total}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Record daily selection signals into signal_records "
                    "for post-validation.")
    ap.add_argument("--signal-date", default=None,
                    help="Signal date YYYY-MM-DD (default: latest in DB)")
    ap.add_argument("--top-n", type=int, default=100,
                    help="Number of top/bottom symbols to record (default 100)")
    args = ap.parse_args()
    return run(signal_date=args.signal_date, top_n=args.top_n)


if __name__ == "__main__":
    raise SystemExit(main())
