"""补 ``margin_data`` 的历史缺口 —— 交易所**官方**接口（方案 A 口径）的 CLI 壳。

为什么需要它（2026-11-23 诊断）
------------------------------------------------
``data/margin.py`` 走 akshare ``macro_china_market_margin_sh/sz``，底层是**金十数据**
的第三方 JSON ``https://cdn.jin10.com/data_center/reports/fs_1.json``。
实测该文件 **4027 条、最新只到 2026-11-05 即停更** ⇒ ``margin_data`` 缺
11-06~11-20 共 11 个交易日；而 ``sync_market_extras`` 是**非阻断**步骤
⇒ 整条链照样 ``[exit code] 0``，**静默 13 天**。

取数与合并逻辑统一放在 ``data.margin_official``（与每日链的 ``_run_margin`` 共用），
本文件只负责「找缺口 → 取数 → 写库 → 打印汇总」，供人工按需回补。

🔴 口径见 ``data/margin_official`` 模块 docstring（方案 A：``short_sell`` 只取沪市）。

用法::

    python tools/backfill_margin_gap.py --dry-run            # 只看不写
    python tools/backfill_margin_gap.py                      # 补全部缺口
    python tools/backfill_margin_gap.py --start 2026-11-06 --end 2026-11-20

退出码：``0`` 成功 / ``2`` 环境错误 / ``4`` 部分交易日失败。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

EXIT_OK = 0
EXIT_ENV = 2
EXIT_PARTIAL = 4


def find_gap_dates(con, start: str | None = None, end: str | None = None) -> list[str]:
    """找出「``daily_kline`` 有成交、``margin_data`` 没有」的交易日（``YYYY-MM-DD``）。"""
    sql = """
        WITH k AS (
            SELECT DISTINCT trade_date FROM daily_kline WHERE trade_date <= CURRENT_DATE
        )
        SELECT k.trade_date FROM k
        WHERE k.trade_date NOT IN (SELECT DISTINCT trade_date FROM margin_data)
    """
    params: list = []
    if start:
        sql += " AND k.trade_date >= ?::DATE"
        params.append(start)
    if end:
        sql += " AND k.trade_date <= ?::DATE"
        params.append(end)
    sql += " ORDER BY k.trade_date"
    return [str(r[0]) for r in con.execute(sql, params).fetchall()]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="backfill_margin_gap.py",
        description="用交易所官方接口补 margin_data 缺口（方案 A 口径）")
    ap.add_argument("--start", default=None, help="起始日 YYYY-MM-DD（默认＝库内全部缺口）")
    ap.add_argument("--end", default=None, help="截止日 YYYY-MM-DD")
    ap.add_argument("--dry-run", action="store_true", help="只取数不写库")
    ap.add_argument("--sleep", type=float, default=0.6, help="深市逐日请求间隔秒（默认 0.6）")
    args = ap.parse_args(argv)

    import duckdb
    try:
        from config import DB_PATH
        db_path = Path(DB_PATH)
    except Exception:                       # noqa: BLE001
        db_path = _ROOT / "data_cache" / "stock_system.duckdb"

    try:
        con = duckdb.connect(str(db_path), read_only=False)
    except Exception as exc:                # noqa: BLE001
        print(f"[err] 库不可写（应用在跑？）：{exc}", file=sys.stderr)
        return EXIT_ENV

    try:
        dates = find_gap_dates(con, args.start, args.end)
        print(f"[gap] 待补 {len(dates)} 个交易日: {dates}")
        if not dates:
            print("[gap] 无缺口，退出")
            return EXIT_OK

        from data.margin_official import build_rows
        df, failed = build_rows(dates, sleep_s=args.sleep, verbose=True)
        if df.empty:
            print("[gap] 一条也没取到，退出", file=sys.stderr)
            return EXIT_PARTIAL

        print(f"[gap] 构造 {len(df)} 行，失败 {len(failed)} 天: {failed}")

        if args.dry_run:
            print("[gap] dry-run：未写库")
            print(df.to_string())
            return EXIT_OK if not failed else EXIT_PARTIAL

        from data.database import insert_margin_data
        n = insert_margin_data(df)
        print(f"[gap] 写入 {n} 行（已存在的日期会被去重追加，不会覆盖）")
        r = con.execute("""SELECT COUNT(*), MIN(trade_date), MAX(trade_date)
                           FROM margin_data""").fetchone()
        print(f"[gap] 表内现状：行={r[0]} 区间={r[1]}~{r[2]}")
    finally:
        con.close()

    return EXIT_OK if not failed else EXIT_PARTIAL


if __name__ == "__main__":
    raise SystemExit(main())
