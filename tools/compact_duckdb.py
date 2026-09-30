"""整理 DuckDB 体积：把库**循环**复制到新文件，直到死块收敛。

背景：复权改造期间 daily_kline / adjust_factor 各被整表重写 4~6 次，
DuckDB 旧版本块没回到空闲表（PRAGMA database_size 显示 free_blocks 只有 232），
文件 1233.5 MB 里真实数据仅 ~282 MB。VACUUM 对这种情况无效（实测回收 0），
唯一可靠办法是 COPY FROM DATABASE 到新文件。

为什么必须**循环**而不是单遍（任务 M10-A，2026-09-30 实测）：
    COPY 会把源库里的索引一并复制到产物，紧随其后的 DROP INDEX 只会把索引占用
    的块标记为**空闲块**（free_blocks），并**不会**让文件缩小。于是单遍产物仍带着
    一大片 free 块：M9 实测第一遍 626.8 → 625.8 MB，但 free_blocks ≈ 152 MB
    （≈24.3%）——等于没收敛。必须再跑一遍「干净 COPY」（此时源已是上一步产物、
    不含索引）才能真正甩掉这些空块，落到 481.3 MB。
    本脚本因此改为「循环 COPY + DROP，直到 free_pct 达标或体积不再明显下降」。

    ⚠️ **规模依赖**（2026-09-30 Lead 补充实测）：上文「DROP 之后文件不缩小」只在
    **库足够大**时成立——大库在 COPY 途中会触发中间 checkpoint，把索引块真的写进
    产物文件，随后的 DROP 只能把它们标成空闲块；小库（≤30 万行）全程留在内存 /
    WAL，DROP 后文件直接缩小、free_pct = 0，单遍即收敛。实测对照：
        100 万行 → 单遍留 free_pct 51.65%，循环 2 轮收敛到 0%；
        300 万行 → 单遍留 free_pct 49.64%，循环 2 轮收敛到 0%；
        生产库（6,143,068 行）→ 单遍即收敛（因 M9 已压过，free_pct 本就 0.77%）。
    **别用小库去验证本循环的必要性**（会得到「单遍就够了」的假象）。

用法：
    python tools/compact_duckdb.py            # 生成 *_compact_pass*.duckdb，不替换
    python tools/compact_duckdb.py --apply    # 校验后替换（旧的存为 *.bak-bloat）
    python tools/compact_duckdb.py --apply --keep-bak
    python tools/compact_duckdb.py --apply --force-overwrite-bak  # 覆盖已存在的 .bak-bloat

收敛参数（模块常量，单测直接引用）：
    _FREE_PCT_TARGET = 2.0   # free_pct ≤ 此值视为已收敛
    _MIN_GAIN_MB     = 1.0   # 与上一轮相比缩小 < 此值视为已收敛
    _MAX_PASSES      = 5     # 兜底上限：无论如何最多跑这么多轮

防呆（--apply 时）：
    若 ``*.bak-bloat`` 已存在，默认**拒绝执行**——因为 ``os.replace(DB, bak)`` 会
    静默覆盖上一次的备份（已知踩过的坑）。只有显式加 ``--force-overwrite-bak``
    才允许覆盖。
"""
from __future__ import annotations

import argparse
import os
import time
from pathlib import Path

import duckdb

_ROOT = Path(__file__).resolve().parent.parent
DB = _ROOT / "data_cache" / "stock_system.duckdb"
MB = 1048576.0

# ── 收敛判据常量（M10-A） ──────────────────────────────────────────────────
_FREE_PCT_TARGET = 2.0   # free_pct ≤ 此值 → 已收敛，停止
_MIN_GAIN_MB = 1.0       # 与上一轮相比缩小不足此值 → 已收敛，停止
_MAX_PASSES = 5          # 兜底：无论如何最多跑这么多轮

# 需在压缩产物里移除的索引（与 data/database.py::_ensure_tables 保持一致）：
#   * idx_adjust_factor_symbol：与主键完全重复（实测占 78.2 MB，从未被使用）；
#   * idx_kline_symbol / idx_kline_date：daily_kline 的冗余二级索引（合计 ~143 MB）。
#     is_unique=False，唯一性由 PRIMARY KEY(symbol, trade_date) 的 ART 保证；删前删后
#     9/9 查询算子树完全一致（DuckDB 1.5.4 扫描从不使用二级 ART 索引）。database.py
#     已同步删除建索引语句，否则下个交易日会被重建。
_DROP_INDEXES = ("idx_adjust_factor_symbol", "idx_kline_symbol", "idx_kline_date")

# 校验时逐表比对行数的关键表（qfq_state 丢了会让应用每次启动白跑一次全量重算）。
_KEY_TABLES = ("daily_kline", "adjust_factor", "xdxr_event", "xdxr_calibration",
               "qfq_state")

# 抽样比对的 symbol（覆盖深市 / 沪市 / 创业板）。
_SAMPLE_SYMBOLS = ("000001", "600519", "300908")

# 校验时必须已从产物移除的冗余二级索引。
_FORBIDDEN_INDEXES = ("idx_kline_symbol", "idx_kline_date")


# ────────────────────────── 纯决策函数（可单测、必须可证伪） ──────────────────────────

def _should_stop(prev_size, cur_size, free_pct,
                 *, target_free_pct=_FREE_PCT_TARGET,
                 min_gain_mb=_MIN_GAIN_MB) -> bool:
    """收敛判据：free_pct 已达标，或体积已不再明显下降。

    Args:
        prev_size: 上一轮产物字节数；``None`` 表示这是第一轮（无上一轮可比）。
        cur_size: 本轮产物字节数。
        free_pct: 本轮产物的空闲块占比（百分数）；``None`` 表示无法测量（总块数为 0）。
        target_free_pct: ``free_pct ≤ 此值`` → 视为收敛。
        min_gain_mb: 相比上一轮缩小不足此值（MB）→ 视为收敛。

    Returns:
        ``True`` 表示可以停止（已收敛）；``False`` 表示应继续下一轮。

    语义（自上而下，命中即返回）：
        1. ``free_pct`` 已知且 ≤ ``target_free_pct`` → 停；
        2. 有上一轮可比且「本轮缩小量 < ``min_gain_mb``」→ 停（再跑也不缩了）；
        3. 否则 → 不停（继续下一轮）。
    """
    if free_pct is not None and free_pct <= target_free_pct:
        return True
    if prev_size is not None and (prev_size - cur_size) < min_gain_mb * MB:
        return True
    return False


def _pass_path(src_db: Path, pass_no: int) -> Path:
    """第 ``pass_no`` 轮产物路径（与源库同目录、加 ``_compact_passN`` 后缀）。"""
    return src_db.with_name(f"{src_db.stem}_compact_pass{pass_no}.duckdb")


def _read_free_pct(path) -> "float | None":
    """读取某 DuckDB 文件的空闲块占比（百分数）。

    连接产物的只读句柄执行 ``PRAGMA database_size``，用 ``free_blocks / total_blocks``
    算占比并四舍五入到 2 位小数。

    Returns:
        free_pct（float）；``total_blocks == 0``（空库 / 小到没有块）时返回 ``None``。
    """
    con = duckdb.connect(str(path), read_only=True)
    try:
        cur = con.execute("PRAGMA database_size")
        cols = [c[0] for c in cur.description]
        row = cur.fetchone()
    finally:
        con.close()
    stats = dict(zip(cols, row)) if row else {}
    total = stats.get("total_blocks") or 0
    free = stats.get("free_blocks") or 0
    if not total:
        return None
    return round(free / total * 100.0, 2)


# ────────────────────────── 循环压缩核心 ──────────────────────────

def _run_compaction_loop(src_db, work_dir=None, *, index_names=_DROP_INDEXES,
                         max_passes=_MAX_PASSES,
                         target_free_pct=_FREE_PCT_TARGET,
                         min_gain_mb=_MIN_GAIN_MB, log=print):
    """循环「COPY FROM DATABASE + DROP INDEX」直到收敛。

    每轮：
        1. 新建临时产物 ``<stem>_compact_passN.duckdb``（存在先删）；
        2. ``ATTACH <上一轮产物> AS src (READ_ONLY)`` + ``ATTACH <本轮产物> AS dst``；
        3. ``COPY FROM DATABASE src TO dst``；
        4. ``DROP INDEX`` 掉 ``index_names``（位于 ``dst.main``）；
        5. ``DETACH`` 两者 → 关闭连接 → 读本轮产物体积与 ``free_pct``；
        6. ``_should_stop`` 判停；不停则把 src 换成本轮产物、删掉上一轮中间产物，继续。

    Args:
        src_db: 源库路径（生产库，**只读**，绝不修改）。
        work_dir: 中间/最终产物目录；``None`` → 与源库同目录。
        index_names: 每轮产物中要 DROP 的索引名。
        max_passes / target_free_pct / min_gain_mb: 收敛参数。
        log: 打印函数（测试可传入静默收集器）。

    Returns:
        ``(final_path, passes, final_free_pct)``：
        最终产物路径、实际执行轮数、最终产物的 free_pct（可能为 ``None``）。
    """
    src_db = Path(src_db)
    work_dir = Path(work_dir) if work_dir is not None else src_db.parent
    src_path = src_db
    prev_size = None
    final_path = None
    passes = 0
    final_free_pct = None

    for pass_no in range(1, max_passes + 1):
        tmp = work_dir / _pass_path(src_db, pass_no).name
        if tmp.exists():
            tmp.unlink()

        con = duckdb.connect()
        try:
            con.execute(f"ATTACH '{src_path.as_posix()}' AS src (READ_ONLY)")
            con.execute(f"ATTACH '{tmp.as_posix()}' AS dst")
            con.execute("COPY FROM DATABASE src TO dst")
            for name in index_names:
                con.execute(f"DROP INDEX IF EXISTS dst.main.{name}")
            con.execute("DETACH dst")
            con.execute("DETACH src")
        finally:
            con.close()

        cur_size = tmp.stat().st_size
        free_pct = _read_free_pct(tmp)
        passes = pass_no
        final_path = tmp
        final_free_pct = free_pct

        print("pass %d: src=%.1f MB -> dst=%.1f MB  free=%s%%" % (
            pass_no,
            src_path.stat().st_size / MB,
            cur_size / MB,
            "n/a" if free_pct is None else "%.2f" % free_pct,
        ))

        # 清理上一轮中间产物（绝不删源库 / 生产库；最终产物保留）。
        if src_path != src_db and Path(src_path) != Path(tmp) and Path(src_path).exists():
            try:
                Path(src_path).unlink()
            except OSError:  # 清理失败不致命：产物仍可用
                pass

        if _should_stop(prev_size, cur_size, free_pct,
                        target_free_pct=target_free_pct,
                        min_gain_mb=min_gain_mb):
            break
        prev_size = cur_size
        src_path = tmp

    return final_path, passes, final_free_pct


# ────────────────────────── 校验（针对最终产物） ──────────────────────────

def _validate(src_db: Path, dst_path: Path) -> bool:
    """校验最终产物：表数 5 表行数 + 3 symbol 抽样 + 两个 kline 索引已移除。

    源库（生产库）始终用于比对行数与抽样值。全部通过返回 ``True``。

    🔴 行数一律**与源库动态比对**，不硬编码魔数：旧版曾硬编码
    ``n != 6_106_596``，库一增长就必然判「行数不符」而拒绝替换。
    """
    src = duckdb.connect(str(src_db), read_only=True)
    con = duckdb.connect(str(dst_path), read_only=True)
    ok = True
    try:
        tables = [r[0] for r in con.execute(
            "SELECT table_name FROM duckdb_tables() WHERE NOT internal").fetchall()]
        print("\n表数 %d" % len(tables))
        for t in _KEY_TABLES:
            n_src = src.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
            n_dst = con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
            flag = "OK" if n_src == n_dst else "✗ 行数不一致"
            print("  %-18s 源 %12s / 新 %12s  %s"
                  % (t, f"{n_src:,}", f"{n_dst:,}", flag))
            if n_src != n_dst:
                ok = False
        for sym in _SAMPLE_SYMBOLS:
            a = src.execute(
                "SELECT trade_date, round(close,4) FROM daily_kline "
                "WHERE trim(symbol)=? ORDER BY trade_date DESC LIMIT 1", [sym]).fetchone()
            b = con.execute(
                "SELECT trade_date, round(close,4) FROM daily_kline "
                "WHERE trim(symbol)=? ORDER BY trade_date DESC LIMIT 1", [sym]).fetchone()
            same = a == b
            print("  %s 源 %s/%s  新 %s/%s  %s"
                  % (sym, a[0], a[1], b[0], b[1], "OK" if same else "✗ 不一致"))
            if not same:
                ok = False
        idx_names = {r[0] for r in con.execute(
            "SELECT index_name FROM duckdb_indexes()").fetchall()}
        for bad in _FORBIDDEN_INDEXES:
            gone = bad not in idx_names
            print("  %-18s %s" % (bad, "已移除 OK" if gone else "✗ 仍存在"))
            if not gone:
                ok = False
    finally:
        con.close()
        src.close()
    return ok


# ────────────────────────── CLI ──────────────────────────

def main() -> int:
    ap = argparse.ArgumentParser(description="循环压缩 DuckDB 体积直到死块收敛")
    ap.add_argument("--apply", action="store_true", help="校验后替换原库")
    ap.add_argument("--keep-bak", action="store_true", help="替换时保留 .bak-bloat")
    ap.add_argument("--force-overwrite-bak", action="store_true",
                    help="允许覆盖已存在的 .bak-bloat（默认拒绝，防静默覆盖上次备份）")
    args = ap.parse_args()

    if not DB.exists():
        print("源库不存在:", DB)
        return 1

    bak = DB.with_name(DB.stem + ".duckdb.bak-bloat")

    # 防呆：os.replace(DB, bak) 会静默覆盖上一次的备份（已知踩过的坑）→ 默认拒绝。
    if args.apply and bak.exists() and not args.force_overwrite_bak:
        print("拒绝执行：备份已存在，--apply 会覆盖它：")
        print("  %s  (%.1f MB)" % (bak, bak.stat().st_size / MB))
        print("若要覆盖，请显式加 --force-overwrite-bak；或先自行备份/移走该文件。")
        return 2

    t0 = time.time()
    final, passes, final_free_pct = _run_compaction_loop(DB, DB.parent)

    old_sz = DB.stat().st_size
    new_sz = final.stat().st_size
    print("原库  %.1f MB" % (old_sz / MB))
    print("新库  %.1f MB" % (new_sz / MB))
    print("节省  %.1f MB (%.1f%%)" % ((old_sz - new_sz) / MB,
                                      100.0 * (old_sz - new_sz) / old_sz))
    print("轮数  %d  (最终 free_pct=%s%%)" % (
        passes, "n/a" if final_free_pct is None else "%.2f" % final_free_pct))
    print("耗时  %.0fs" % (time.time() - t0))

    ok = _validate(DB, final)

    if not ok:
        print("\n校验未通过，已保留原库，产物路径:", final)
        return 1

    if not args.apply:
        print("\n[dry-run] 未替换。加 --apply 生效。产物:", final)
        return 0

    os.replace(DB, bak)
    os.replace(final, DB)
    print("\n已替换：原库存为 %s" % bak.name)
    print("现库 %.1f MB" % (DB.stat().st_size / MB))
    if not args.keep_bak and bak.exists():
        bak.unlink()
        print("已删除 %s" % bak.name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
