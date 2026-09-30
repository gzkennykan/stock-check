"""DuckDB「等值查静默丢行」常驻哨兵 CLI。

背景
----
DuckDB 的 filter_pushdown 优化器 + 过期行组 zone-map 统计，会让
`WHERE symbol = ?` 这类等值查整块跳过、**静默返回空集**（曾致全库
5,241/5,252 只股票读不到数据，且返回的"看起来很正常"）。
本脚本周期性跑一次对照体检：等值查 vs 范围查（>= v AND <= v），两者必须相等。

除了一致性，本哨兵还盯「死块比例」（`free_pct`）：删除/覆盖后 DuckDB
文件里会留下空闲块，free_pct 偏高说明需要跑压缩回收；free_pct 超阈时
退出码转为 **3**，从而能被调度 / CI 当作告警信号（不再只是 print）。

用法
----
    python tools/check_db_integrity.py                    # 抽样 200，人读摘要
    python tools/check_db_integrity.py --sample 500       # 加大抽样
    python tools/check_db_integrity.py --json             # 机器可读（接调度/CI）
    python tools/check_db_integrity.py --db path.duckdb   # 体检指定库文件
    python tools/check_db_integrity.py --max-free-pct 20  # 自定义死块告警阈值
    python tools/check_db_integrity.py --no-bloat-alert   # 关闭死块告警（退回 0/2）

退出码
------
    0  ok=True 且（未开死块告警 或 free_pct <= 阈值）
    2  发现不一致（等值查 vs 范围查不符；优先级最高，压过死块告警）
    3  等值查一致，但死块偏多（free_pct 严格大于 --max-free-pct）

    优先级：2（不一致）> 3（死块超阈）> 0。
    用 `--no-bloat-alert` 关闭死块告警后，只余 0 / 2 两态（与旧行为一致）。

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


def bloat_exceeded(result: dict, max_free_pct: float) -> bool:
    """判断死块比例是否超阈。

    :param result: ``check_index_integrity`` 返回的 dict（含 ``db_size``）。
    :param max_free_pct: 阈值（百分比）。free_pct **严格大于** 此值才算超阈。
    :return: ``free_pct`` 存在且严格大于阈值 → True；
             ``free_pct`` 为 None / ``db_size`` 缺失或为 None → False。
    """
    fp = (result.get("db_size") or {}).get("free_pct")
    if fp is None:
        return False
    return fp > max_free_pct


def evaluate_exit_code(result: dict, max_free_pct: float,
                       *, bloat_alert: bool = True) -> int:
    """按体检结果决定进程退出码。

    优先级：等值查不一致（2）最高，其次死块超阈（3），否则健康（0）。

    :param result: ``check_index_integrity`` 返回的 dict。
    :param max_free_pct: 死块比例阈值（百分比），透传给 :func:`bloat_exceeded`。
    :param bloat_alert: 是否开启死块告警；False 时退回 0/2 两态。
    :return: 0=健康且无死块超阈；2=等值查不一致；3=一致但死块超阈。
    """
    if not result.get("ok"):
        return 2
    if bloat_alert and bloat_exceeded(result, max_free_pct):
        return 3
    return 0


def _print_summary(r: dict, max_free_pct: float,
                   bloat_alert: bool = True) -> None:
    """打印人类可读摘要。

    :param r: ``check_index_integrity`` 返回的 dict。
    :param max_free_pct: 死块比例阈值（百分比）。
    :param bloat_alert: 是否开启死块告警。
    """
    ds = r.get("db_size") or {}
    fp = ds.get("free_pct")
    bloat = bloat_alert and bloat_exceeded(r, max_free_pct)

    print("=== DuckDB 等值查完整性自检（等值查 vs 范围查）===")
    print(f"  检查时间  : {r.get('checked_at')}")
    print(f"  daily_kline 总行数 : {r.get('total_rows'):,}")
    print(f"  库体积块信息 : total={ds.get('total_blocks')} "
          f"used={ds.get('used_blocks')} free={ds.get('free_blocks')} "
          f"free_pct={fp}%")
    if bloat:
        print(f"  ⚠ free_pct={fp}% 超过阈值 {max_free_pct}%（死块偏多）→ "
              f"建议 python tools/compact_duckdb.py")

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
        if bloat:
            print("\n结论：✓ 等值查与范围查一致；⚠ 但死块偏多（free_pct 超阈）"
                  "→ 退出码 3，建议 python tools/compact_duckdb.py 回收空间。")
        else:
            print("\n结论：ok ✓  等值查与范围查完全一致，未发现静默丢行。")
    else:
        print("\n结论：✗ 不一致！疑似 filter_pushdown 静默丢行复发。")
        print("      先确认 get_connection() 中的 "
              "SET disabled_optimizers='filter_pushdown' 仍生效；")
        print("      若已生效仍不一致，考虑重建库文件（tools/rebuild_kline_from_tdx.py 等）。")
        print("      退出码 2（等值查不一致优先于死块告警）。")


def main(argv=None) -> int:
    """CLI 入口：返回 0（健康）/ 2（等值查不一致）/ 3（死块超阈）。"""
    ap = argparse.ArgumentParser(
        description="DuckDB 等值查静默丢行自检（只读）")
    ap.add_argument("--sample", type=int, default=200,
                    help="symbol / trade_date 各抽样个数（默认 200）")
    ap.add_argument("--json", action="store_true",
                    help="以 JSON 输出完整结果（机器可读）")
    ap.add_argument("--db", default="",
                    help="体检指定库文件（默认使用生产库 config.DB_PATH）")
    ap.add_argument("--max-free-pct", type=float, default=_FREE_PCT_HINT,
                    help=f"死块告警阈值，free_pct 严格大于此值 → 退出码 3"
                         f"（默认 {_FREE_PCT_HINT}）")
    ap.add_argument("--no-bloat-alert", action="store_true",
                    help="关闭死块告警（退出码退回 0 / 2 两态）")
    args = ap.parse_args(argv)

    import data.database as dbmod
    if args.db:
        # 覆盖模块级 DB_PATH（get_connection 引用同一全局）
        dbmod.DB_PATH = Path(args.db)

    result = dbmod.check_index_integrity(sample=args.sample)

    if args.json:
        # 在体检结果之上追加死块判定，便于调度/CI 直接消费；
        # 不改 data.database.check_index_integrity 的返回结构。
        out = dict(result)
        out["free_pct_limit"] = args.max_free_pct
        out["bloat_exceeded"] = bloat_exceeded(result, args.max_free_pct)
        print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    else:
        _print_summary(result, args.max_free_pct,
                       bloat_alert=not args.no_bloat_alert)

    return evaluate_exit_code(result, args.max_free_pct,
                              bloat_alert=not args.no_bloat_alert)


if __name__ == "__main__":
    raise SystemExit(main())
