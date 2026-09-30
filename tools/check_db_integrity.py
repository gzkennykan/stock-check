"""DuckDB「等值查静默丢行 + 主键索引不一致」常驻哨兵 CLI。

背景
----
DuckDB 的 filter_pushdown 优化器 + 过期行组 zone-map 统计，会让
`WHERE symbol = ?` 这类等值查整块跳过、**静默返回空集**（曾致全库
5,241/5,252 只股票读不到数据，且返回的"看起来很正常"）。
本脚本周期性跑一次对照体检：等值查 vs 范围查（>= v AND <= v），两者必须相等。

除了一致性，本哨兵还盯两件事：

1. **死块比例**（`free_pct`）：删除/覆盖后 DuckDB 文件里会留下空闲块，
   free_pct 偏高说明需要跑压缩回收；free_pct 超阈时退出码转为 **3**，
   从而能被调度 / CI 当作告警信号（不再只是 print）。
2. **主键索引与数据一致性**（新增，`--pk-probe`）：`daily_kline` 的主键
   ART 索引 / zone-map 若与真实数据行不一致，等值查 `symbol = ?` 会少于
   全扫 `trim(symbol) = ?`。2026-09-26 / 09-27 / 09-30 三次每日同步的
   `refresh_qfq` 第 (3) 步 `INSERT OR REPLACE ... Duplicate key` 崩溃，
   根因即此。该探针**纯只读**，能在**下一次同步之前**把坏库揪出来。

用法
----
    python tools/check_db_integrity.py                    # 抽样 200，人读摘要
    python tools/check_db_integrity.py --sample 500       # 加大抽样
    python tools/check_db_integrity.py --json             # 机器可读（接调度/CI）
    python tools/check_db_integrity.py --db path.duckdb   # 体检指定库文件
    python tools/check_db_integrity.py --max-free-pct 20  # 自定义死块告警阈值
    python tools/check_db_integrity.py --no-bloat-alert   # 关闭死块告警
    python tools/check_db_integrity.py --pk-sample 50     # 主键探针采样条数
    python tools/check_db_integrity.py --no-pk-probe      # 关闭主键索引探针

退出码
------
    0  一切正常（等值查一致、主键索引一致、且未开死块告警或 free_pct <= 阈值）
    2  体检本身失败（库打不开 / 抽样抛异常）或等值查 vs 范围查不一致
       —— 优先级最高，压过 4 与 3
    4  主键索引与数据不一致（等值查 `key = ?` 少于全扫 `trim(key) = ?`，
       或全表计数不一致）—— 新增
    3  等值查一致、主键索引一致，但死块偏多（free_pct 严格大于 --max-free-pct）
       —— 可用 --no-bloat-alert 关闭

    优先级：2 > 4 > 3 > 0（同时命中多个时返回优先级最高的那个）。
    用 `--no-bloat-alert` 关闭死块告警后，只余 0 / 2 / 4 三态。
    用 `--no-pk-probe` 关闭主键索引探针后，不会返回 4。

    ⚠ **退出码 4 的语义边界**：本工具的 `4` = 「库内**索引/数据不一致**」，
    与 `tools/check_data_freshness.py` 的 `4` = 「数据**超期**」是**不同可执行
    文件的不同语义，切勿混淆**。二者各自独立、互不依赖。

⚠ 说明：主键探针检测的是「等值查路径（ART 索引 / zone-map）与真实数据行数
**不一致**」——该损坏库里 **至少同时存在两种表现**：

  * **zone-map 丢行**：默认优化器下 `symbol = ?`（zone-map 整块跳过）少于
    全扫 `trim(symbol) = ?`；一旦 `SET disabled_optimizers='filter_pushdown'`
    就会被**完全掩盖**（实测同一坏库：1250 → 1253）。也正因如此，本探针
    **不能**复用 `get_connection()`（它恰好禁用了 filter_pushdown，会漏报）。
  * **ART 索引项不一致**：即便禁用 filter_pushdown，在该坏库上执行
    `DELETE FROM daily_kline WHERE symbol='000001'` 仍会 FATAL：
    `Failed to delete all rows from index. Only deleted 0 out of 1 rows`
    （DuckDB 自报索引项删不掉）。

因此本探针**不强行区分**是 zone-map 还是 ART 索引，两者都是**必须报警的库
内部不一致**，一律报 4。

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
# 主键探针：按 key 升序 / 降序各补的极值条数（避免只看热门 key）
_PK_EDGE = 5


# ─────────────────────────── 纯函数层（不碰 IO） ───────────────────────────

def classify_pk_probe(whole_eq: int, whole_full: int,
                      samples: list[dict]) -> dict:
    """纯函数：判定「等值查 vs 全扫」是否一致（不碰 IO，便于单测）。

    入参全是**数字 / 普通 dict**，不依赖 DuckDB，因此「坏索引」造不出来的
    场景也能在单测里直接喂数字验证判别逻辑。

    :param whole_eq: 全表等值查计数（真实取数见 :func:`probe_pk_index_consistency`）。
    :param whole_full: 全表全扫计数。
    :param samples: 逐 key 采样结果，每项形如
        ``{"symbol": "000001", "eq": 1250, "full": 1253}``；``symbol`` 仅作标识。
    :return: dict::

            {
              "ok": bool,                     # 全部一致 → True
              "whole_table": {"eq":.., "full":.., "diff":.., "inconsistent": bool},
              "mismatches": [{"symbol":.., "eq":.., "full":.., "diff":..}, ...],
              "checked": int,                 # 实际判定的样本数
            }

    规则：``whole_eq != whole_full`` → 不一致；任一 ``sample["eq"] !=
    sample["full"]`` → 不一致。``ok = not 不一致``。
    """
    whole_eq = int(whole_eq)
    whole_full = int(whole_full)
    whole_table = {
        "eq": whole_eq,
        "full": whole_full,
        "diff": whole_full - whole_eq,
        "inconsistent": whole_eq != whole_full,
    }

    mismatches: list[dict] = []
    for s in samples:
        eq = int(s["eq"])
        full = int(s["full"])
        if eq == full:
            continue
        mismatches.append({
            "symbol": s.get("symbol"),
            "eq": eq,
            "full": full,
            "diff": full - eq,
        })

    return {
        "ok": (not whole_table["inconsistent"]) and not mismatches,
        "whole_table": whole_table,
        "mismatches": mismatches,
        "checked": len(samples),
    }


# ─────────────────────────────── IO 层 ───────────────────────────────

def _sample_keys(conn, table: str, key_col: str, sample_size: int) -> list:
    """**确定性**采样 key 列表（禁止随机，保证结果可复现）。

    采样规则（写死，便于复现日报）：
      1. 频次最高的 ``sample_size`` 个 key：``GROUP BY key ORDER BY
         count(*) DESC, key ASC LIMIT sample_size``；
      2. 再补按 key **升序**前 :data:`_PK_EDGE`（5）个与**降序**前
         :data:`_PK_EDGE`（5）个（覆盖极值，避免只看热门 key）；
      3. 三部分**按出现顺序去重**合并。

    :param conn: 只读 DuckDB 连接。
    :param table: 目标表名（调用方保证是可信常量）。
    :param key_col: 主键列名（调用方保证是可信常量）。
    :param sample_size: 频次采样条数。
    :return: key 列表（保持去重后的稳定顺序）。
    """
    picked: list = []
    seen: set = set()

    def _add(rows) -> None:
        for (v,) in rows:
            if v not in seen:
                seen.add(v)
                picked.append(v)

    if sample_size > 0:
        _add(conn.execute(
            f"SELECT {key_col} FROM {table} GROUP BY {key_col} "
            f"ORDER BY count(*) DESC, {key_col} ASC LIMIT ?",
            [int(sample_size)]).fetchall())
    _add(conn.execute(
        f"SELECT {key_col} FROM {table} GROUP BY {key_col} "
        f"ORDER BY {key_col} ASC LIMIT ?", [_PK_EDGE]).fetchall())
    _add(conn.execute(
        f"SELECT {key_col} FROM {table} GROUP BY {key_col} "
        f"ORDER BY {key_col} DESC LIMIT ?", [_PK_EDGE]).fetchall())
    return picked


def probe_pk_index_consistency(conn, table: str = "daily_kline",
                               key_col: str = "symbol",
                               sample_size: int = 20) -> dict:
    """只读探针：检测主键索引 / zone-map 与真实数据是否一致。

    对照「等值查路径」与「全扫路径」：

    * 全表：``SELECT count(*)`` vs ``SELECT count(*) WHERE trim(key) IS NOT NULL``；
    * 逐样本：``SELECT count(*) WHERE key = ?``（可能走 ART 索引 / zone-map）
      vs ``SELECT count(*) WHERE trim(key) = ?``（函数包裹，强制全扫）。

    ⚠ **必须用默认优化器（filter_pushdown 开启）的只读连接**：实测在同一坏库上，
    ``SET disabled_optimizers='filter_pushdown'`` 后 ``key = ?`` 与 ``trim(key) = ?``
    会**重新变成一致**（zone-map 丢行被掩盖）。因此本探针**不能**复用
    ``get_connection()``（它禁用了 filter_pushdown），须另开一条干净的只读连接，
    且要在 ``check_index_integrity`` **之前**运行（后者会缓存一条读连接，
    导致同文件不同 config 无法再开只读连接）。

    该损坏库**至少同时存在两种表现**：上述 **zone-map 丢行**（本探针抓的就是它），
    以及 **ART 索引项不一致**——后者即便禁用 filter_pushdown 也仍会暴露，实测
    ``DELETE FROM daily_kline WHERE symbol='000001'`` 报 FATAL
    ``Failed to delete all rows from index. Only deleted 0 out of 1 rows``。
    本探针不强行区分两者，凡不一致一律报警。

    逐样本 key 采用确定性采样（见 :func:`_sample_keys`），最后交给
    :func:`classify_pk_probe` 判定。

    :param conn: **只读** DuckDB 连接（调用方负责打开与关闭）。
    :param table: 目标表名，默认 ``daily_kline``。
    :param key_col: 主键首列名，默认 ``symbol``。
    :param sample_size: 频次采样条数，默认 20。
    :return: :func:`classify_pk_probe` 的返回，另附
        ``table`` / ``key_col`` / ``sampled`` 三个上下文键。
    """
    sample_size = max(0, int(sample_size))

    whole_eq = int(conn.execute(
        f"SELECT count(*) FROM {table}").fetchone()[0])
    whole_full = int(conn.execute(
        f"SELECT count(*) FROM {table} "
        f"WHERE trim({key_col}) IS NOT NULL").fetchone()[0])

    sampled = _sample_keys(conn, table, key_col, sample_size)

    samples: list[dict] = []
    for key in sampled:
        eq = int(conn.execute(
            f"SELECT count(*) FROM {table} WHERE {key_col} = ?",
            [key]).fetchone()[0])
        full = int(conn.execute(
            f"SELECT count(*) FROM {table} WHERE trim({key_col}) = ?",
            [key]).fetchone()[0])
        samples.append({"symbol": key, "eq": eq, "full": full})

    result = classify_pk_probe(whole_eq, whole_full, samples)
    result["table"] = table
    result["key_col"] = key_col
    result["sampled"] = [str(k) for k in sampled]
    return result


def _connect_readonly(db_path):
    """打开只读 DuckDB 连接。

    :param db_path: 库文件路径。
    :return: ``(conn, None)`` 成功；``(None, 错误信息字符串)`` 失败
        （库不存在 / 被其它进程独占等）。
    """
    import duckdb
    try:
        return duckdb.connect(str(db_path), read_only=True), None
    except Exception as exc:  # noqa: BLE001 - 需把原因原样回报给用户
        return None, str(exc)


# ─────────────────────────── 退出码 / 摘要 ───────────────────────────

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
                       *, bloat_alert: bool = True,
                       pk_result: dict | None = None) -> int:
    """按体检结果决定进程退出码。

    优先级（显式按序判断）：**2 > 4 > 3 > 0**。

    * ``2``：``result["ok"]`` 为 False（等值查不一致 / 体检本身失败）；
    * ``4``：主键索引与数据不一致（``pk_result["ok"]`` 为 False）；
    * ``3``：主键一致但死块超阈（``bloat_alert`` 开启且 free_pct 严格超阈）；
    * ``0``：以上都不命中。

    :param result: ``check_index_integrity`` 返回的 dict。
    :param max_free_pct: 死块比例阈值（百分比），透传给 :func:`bloat_exceeded`。
    :param bloat_alert: 是否开启死块告警；False 时不死块判定。
    :param pk_result: :func:`probe_pk_index_consistency` 的返回；``None``
        （探针关闭或库不可达）时不参与判定，保持旧行为。
    :return: 0 / 2 / 3 / 4，取命中里优先级最高者。
    """
    if not result.get("ok"):
        return 2
    if pk_result is not None and not pk_result.get("ok", True):
        return 4
    if bloat_alert and bloat_exceeded(result, max_free_pct):
        return 3
    return 0


def _print_db_unavailable(exc: Exception, db_path) -> None:
    """打印「库打不开 / 体检失败」的中文提示（优雅降级，不崩）。"""
    print("=== DuckDB 等值查完整性自检（等值查 vs 范围查）===")
    print(f"  ✗ 无法读取库文件：{db_path}")
    print(f"    原因：{exc}")
    print("     若库正被 Streamlit 等应用独占（File is already open / "
          "另一个程序正在使用此文件），请先关闭该应用再重跑。")
    print("     退出码 2（体检本身失败）。")


def _print_pk_unavailable(reason) -> None:
    """打印「主键索引探针未能运行」的提示（不改退出码）。"""
    print(f"  ⚠ 主键索引探针未能运行：{reason}")
    print("    （库被独占或不存在时按「不可用」处理，不改变退出码。）")


def _print_summary(r: dict, max_free_pct: float,
                   bloat_alert: bool = True,
                   pk_result: dict | None = None) -> None:
    """打印人类可读摘要。

    :param r: ``check_index_integrity`` 返回的 dict。
    :param max_free_pct: 死块比例阈值（百分比）。
    :param bloat_alert: 是否开启死块告警。
    :param pk_result: 主键索引探针返回；None 表示未运行。
    """
    ds = r.get("db_size") or {}
    fp = ds.get("free_pct")
    bloat = bloat_alert and bloat_exceeded(r, max_free_pct)
    pk_bad = pk_result is not None and not pk_result.get("ok")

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

    if pk_result is not None:
        wt = pk_result.get("whole_table") or {}
        flag = "✓ 一致" if not pk_bad else f"✗ {len(pk_result.get('mismatches') or [])} 个不一致"
        print(f"  主键索引探针 : 全表 eq={wt.get('eq')} full={wt.get('full')} "
              f"采样 {pk_result.get('checked')} 个 → {flag}")
        if pk_bad:
            for m in (pk_result.get("mismatches") or [])[:_MAX_LIST]:
                print(f"     {m['symbol']}: eq={m['eq']} full={m['full']} "
                      f"（丢 {m['diff']} 行）")

    if r.get("ok"):
        if pk_bad:
            print("\n结论：✗ 主键索引与数据不一致（等值查 < 全扫）→ 退出码 4。")
            print("      疑似坏 ART 索引 / zone-map 失配 —— 建议在下次同步前"
                  "重建库文件或压缩回收（python tools/compact_duckdb.py）。")
        elif bloat:
            print("\n结论：✓ 等值查与范围查一致；⚠ 但死块偏多（free_pct 超阈）"
                  "→ 退出码 3，建议 python tools/compact_duckdb.py 回收空间。")
        else:
            print("\n结论：ok ✓  等值查与范围查完全一致，未发现静默丢行。")
    else:
        print("\n结论：✗ 不一致！疑似 filter_pushdown 静默丢行复发。")
        print("      先确认 get_connection() 中的 "
              "SET disabled_optimizers='filter_pushdown' 仍生效；")
        print("      若已生效仍不一致，考虑重建库文件（tools/rebuild_kline_from_tdx.py 等）。")
        print("      退出码 2（等值查不一致优先于主键索引 / 死块告警）。")


def main(argv=None) -> int:
    """CLI 入口：返回 0 / 2 / 3 / 4（见模块 docstring 退出码表）。"""
    ap = argparse.ArgumentParser(
        description="DuckDB 等值查静默丢行 + 主键索引一致性自检（只读）")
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
                    help="关闭死块告警（不再返回 3）")
    ap.add_argument("--pk-probe", dest="pk_probe", action="store_true",
                    default=True,
                    help="开启主键索引一致性探针（默认开启）")
    ap.add_argument("--no-pk-probe", dest="pk_probe", action="store_false",
                    help="关闭主键索引一致性探针（不再返回 4）")
    ap.add_argument("--pk-sample", type=int, default=20,
                    help="主键探针频次采样条数（默认 20）")
    args = ap.parse_args(argv)

    import data.database as dbmod
    if args.db:
        # 覆盖模块级 DB_PATH（get_connection 引用同一全局）
        dbmod.DB_PATH = Path(args.db)
    db_path = dbmod.DB_PATH

    # 1) 主键索引探针必须**先跑**，且用默认优化器的干净只读连接。
    #    原因：check_index_integrity 经 get_connection() 会缓存一条
    #    read_only=False 的连接且不会真正 close（_SharedConnection.close 为
    #    no-op），此后无法再以 read_only=True（不同 config）打开同一文件；
    #    且 get_connection() 禁用了 filter_pushdown，会**掩盖** zone-map 丢行
    #    （详见 probe_pk_index_consistency docstring）。
    pk_result = None
    if args.pk_probe:
        conn, err = _connect_readonly(db_path)
        if conn is None:
            # --json 模式下不得往 stdout 混入人类可读文本（会破坏可解析性）
            if not args.json:
                _print_pk_unavailable(err)
        else:
            try:
                pk_result = probe_pk_index_consistency(
                    conn, sample_size=args.pk_sample)
            except Exception as exc:  # noqa: BLE001 - 探针失败按不可用处理
                if not args.json:
                    _print_pk_unavailable(str(exc))
                pk_result = None
            finally:
                conn.close()

    # 2) 再跑「等值查 vs 范围查」体检。
    try:
        result = dbmod.check_index_integrity(sample=args.sample)
    except Exception as exc:  # noqa: BLE001 - 库被独占 / 损坏时优雅降级
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc),
                              "db_path": str(db_path)},
                             ensure_ascii=False, indent=2))
        else:
            _print_db_unavailable(exc, db_path)
        return 2

    if args.json:
        # 在体检结果之上追加死块 / 主键索引判定，便于调度/CI 直接消费；
        # 不改 data.database.check_index_integrity 的返回结构。
        out = dict(result)
        out["free_pct_limit"] = args.max_free_pct
        out["bloat_exceeded"] = bloat_exceeded(result, args.max_free_pct)
        out["pk_index"] = pk_result
        print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    else:
        _print_summary(result, args.max_free_pct,
                       bloat_alert=not args.no_bloat_alert,
                       pk_result=pk_result)

    return evaluate_exit_code(result, args.max_free_pct,
                              bloat_alert=not args.no_bloat_alert,
                              pk_result=pk_result)


if __name__ == "__main__":
    raise SystemExit(main())
