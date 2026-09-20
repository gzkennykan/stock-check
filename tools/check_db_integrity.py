"""DuckDB「等值查静默丢行」常驻哨兵 CLI。

背景
----
DuckDB 的 filter_pushdown 优化器 + 过期行组 zone-map 统计，会让
`WHERE symbol = ?` 这类等值查整块跳过、**静默返回空集**（曾致全库
5,241/5,252 只股票读不到数据，且返回的"看起来很正常"）。
本脚本周期性跑一次对照体检：等值查 vs 范围查（>= v AND <= v），两者必须相等。

用法
----
    python tools/check_db_integrity.py                 # 抽样 200，人读摘要
    python tools/check_db_integrity.py --sample 500    # 加大抽样
    python tools/check_db_integrity.py --json          # 机器可读（接调度/CI）
    python tools/check_db_integrity.py --db path.duckdb  # 体检指定库文件

退出码
------
    0  ok=True（健康）
    2  发现不一致（便于接进调度 / CI 告警）

说明：本脚本**只读**，不建表、不写库，也不会触发任何同步/回填路径。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# free_pct 超过此值提示可做压缩（死块偏多）
_FREE_PCT_HINT = 30.0
# 摘要里最多列出多少条不一致明细
_MAX_LIST = 20


def _print_summary(r: dict) -> None:
    """打印人类可读摘要。"""
    ds = r.get("db_size") or {}
    fp = ds.get("free_pct")
    print("=== DuckDB 等值查完整性自检（等值查 vs 范围查）===")
    print(f"  检查时间  : {r.get('checked_at')}")
    print(f"  daily_kline 总行数 : {r.get('total_rows'):,}")
    print(f"  库体积块信息 : total={ds.get('total_blocks')} "
          f"used={ds.get('used_blocks')} free={ds.get('free_blocks')} "
          f"free_pct={fp}%")
    if fp is not None and fp > _FREE_PCT_HINT:
        print(f"  ⚠ free_pct={fp}% 偏高（死块多）→ 建议 python tools/compact_duckdb.py")

    for label, cnt_key, bad_key in (
            ("symbol", "checked_symbols", "bad_symbols"),
            ("trade_date", "checked_dates", "bad_dates")):
        bad = r.get(bad_key) or []
        flag = "✓ 一致" if not bad else f"✗ {len(bad)} 个不一致"
        print(f"  {label:<11} 抽样 {r.get(cnt_key):>4} 个 → {flag}")

    for label, bad_key in (("symbol", "bad_symbols"),
                           ("trade_date", "bad_dates")):
        bad = r.get(bad_key) or []
        if not bad:
            continue
        print(f"  ── {label} 不一致明细（最多 {_MAX_LIST} 条）:")
        for b in bad[:_MAX_LIST]:
            print(f"     {b['value']}: eq={b['eq']} range={b['range']} "
                  f"（丢 {b['range'] - b['eq']} 行）")
        if len(bad) > _MAX_LIST:
            print(f"     … 另有 {len(bad) - _MAX_LIST} 条")

    if r.get("ok"):
        print("\n结论：ok ✓  等值查与范围查完全一致，未发现静默丢行。")
    else:
        print("\n结论：✗ 不一致！疑似 filter_pushdown 静默丢行复发。")
        print("      先确认 get_connection() 中的 "
              "SET disabled_optimizers='filter_pushdown' 仍生效；")
        print("      若已生效仍不一致，考虑重建库文件（tools/rebuild_kline_from_tdx.py 等）。")


def main(argv=None) -> int:
    """CLI 入口：返回 0（健康）或 2（不一致）。"""
    ap = argparse.ArgumentParser(
        description="DuckDB 等值查静默丢行自检（只读）")
    ap.add_argument("--sample", type=int, default=200,
                    help="symbol / trade_date 各抽样个数（默认 200）")
    ap.add_argument("--json", action="store_true",
                    help="以 JSON 输出完整结果（机器可读）")
    ap.add_argument("--db", default="",
                    help="体检指定库文件（默认使用生产库 config.DB_PATH）")
    args = ap.parse_args(argv)

    import data.database as dbmod
    if args.db:
        # 覆盖模块级 DB_PATH（get_connection 引用同一全局）
        dbmod.DB_PATH = Path(args.db)

    result = dbmod.check_index_integrity(sample=args.sample)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        _print_summary(result)

    return 0 if result.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
