"""M10-A 守卫：``compact_duckdb`` 的循环压缩（COPY 直到 free_pct 收敛）。

背景 / 为什么需要这个守卫
-------------------------
``tools/compact_duckdb.py`` 原先是「单遍 COPY + DROP INDEX」。但 DROP INDEX 释放的
块只会变成产物里的**空闲块**（free_blocks），**不会**让文件缩小——M9 实测第一遍
626.8 → 625.8 MB，但 ``free_blocks ≈ 152 MB``（≈24.3%），等于没收敛；必须再跑一遍
「干净 COPY」才落到 481.3 MB。任务 M10-A 把流程改成「循环 COPY + DROP，直到
``free_pct ≤ 2%`` 或体积不再明显下降」。

⚠️ 该「DROP 不缩小文件」的说法**只在库足够大时成立**（大库 COPY 途中会中间
checkpoint 把索引块写盘）——≤30 万行的小库单遍即收敛。本测试因此用 **100 万行**
建库，确保能复现「单遍留 ≈51% free」。完整对照数据见 ``tools/compact_duckdb.py``
模块 docstring 的「规模依赖」段。

回退本改动后哪条断言会红（证伪力清单）
------------------------------------
1. 若 ``_should_stop`` 被改成「恒 True」（即回到单遍语义）：
   * ``test_should_stop_m9_real_numbers`` 的第 1、3 条（均期望 ``False``：free 高、
     继续）必红；
   * ``test_should_stop_free_pct_boundary`` 中期望 ``False`` 的两条必红。
2. 若循环 helper 被删掉 / 退回单遍，``test_loop_reaches_convergence_on_small_db``
   的「单遍 free 仍高 → 循环轮数 ≥ 2」与「收敛后 free ≤ target」断言必红。

设计
----
* ``_should_stop`` 是**纯函数**，直接用 M9 真实数字单测（无需建库），覆盖
  「继续 / 停止」两侧。
* 集成测试在 ``tmp_path`` 自建小 DuckDB（100 万行 daily_kline + 两条二级索引），
  **绝不碰生产库**。实测：单遍 COPY 后 ``free_pct ≈ 51%``（>2%），循环恰好走
  **2 轮**收敛到 ``free_pct = 0%``。
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import duckdb

_ROOT = Path(__file__).resolve().parent.parent


def _load_compact():
    """按文件路径加载被测模块（``tools`` 不是包，不能用 ``import tools.x``）。"""
    spec = importlib.util.spec_from_file_location(
        "compact_duckdb_under_test", _ROOT / "tools" / "compact_duckdb.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


compact = _load_compact()
MB = compact.MB


# ────────────────────────── 纯函数：_should_stop ──────────────────────────

def test_convergence_constants():
    """收敛参数就是这三条（改动它们会改变全流程语义，需显式评审）。"""
    assert compact._FREE_PCT_TARGET == 2.0
    assert compact._MIN_GAIN_MB == 1.0
    assert compact._MAX_PASSES == 5


def test_should_stop_m9_real_numbers():
    """用 M9（2026-09-30）真实数字钉死「继续 / 停止」两侧。"""
    # 1) 第一遍：free 仍高、且无上一轮可比 → **必须继续**（这正是单遍不够的原因）。
    assert compact._should_stop(None, 625.8 * MB, 24.3) is False
    # 2) 已收敛：free 0.8% ≤ 2% → 停。
    assert compact._should_stop(625.8 * MB, 481.3 * MB, 0.8) is True
    # 3) 承重：没明显缩小（626.8 → 625.8，增益恰 1.0 MB 未超过阈值）且 free 仍高
    #    → **必须继续**。若有人删掉「继续」逻辑、让 _should_stop 恒 True，此断言必红。
    assert compact._should_stop(626.8 * MB, 625.8 * MB, 24.3) is False


def test_should_stop_free_pct_unknown_and_no_prev():
    """free_pct 未知（total_blocks=0）且无上一轮 → 无法判收敛 → False（靠 _MAX_PASSES 兜底）。"""
    assert compact._should_stop(None, 100 * MB, None) is False


def test_should_stop_free_pct_boundary():
    """free_pct 阈值与「缩小量」阈值的边界两侧。"""
    # free_pct 恰等于目标 → 停（<=）。
    assert compact._should_stop(None, 500 * MB, compact._FREE_PCT_TARGET) is True
    # free_pct 略高于目标 → 停不了。
    assert compact._should_stop(None, 500 * MB, compact._FREE_PCT_TARGET + 0.01) is False
    # 明显缩小（>1 MB）但 free 仍高 → 继续。
    assert compact._should_stop(500 * MB, 400 * MB, 30.0) is False
    # 缩小不足（0.5 MB < 1 MB）且 free 高 → 停（再跑也不缩了）。
    assert compact._should_stop(500 * MB, 499.5 * MB, 30.0) is True


# ────────────────────────── 集成测试（tmp_path 自建库） ──────────────────────────

_KLINE_ROWS = 1_000_000


def _build_small_db(path: Path) -> None:
    """建一个带两条二级索引的小库；数据量足以让「DROP 索引」产生显著 free 块。"""
    con = duckdb.connect(str(path))
    try:
        con.execute(
            "CREATE TABLE daily_kline(symbol VARCHAR, trade_date DATE, close DOUBLE)")
        con.execute(
            "INSERT INTO daily_kline "
            "SELECT printf('%06d', i % 3000), "
            "DATE '2020-01-01' + INTERVAL (i % 500) DAY, i * 1.5 "
            f"FROM range({_KLINE_ROWS}) tbl(i)")
        con.execute(
            "CREATE TABLE adjust_factor(symbol VARCHAR, trade_date DATE, factor DOUBLE)")
        con.execute(
            "INSERT INTO adjust_factor "
            "SELECT printf('%06d', i % 3000), "
            "DATE '2020-01-01' + INTERVAL (i % 500) DAY, 1.0 "
            "FROM range(50000) tbl(i)")
        con.execute("CREATE INDEX idx_kline_symbol ON daily_kline(symbol)")
        con.execute("CREATE INDEX idx_kline_date ON daily_kline(trade_date)")
    finally:
        con.close()


def _naive_single_pass(src: Path, dst: Path) -> Path:
    """手工复刻**旧**的单遍行为（COPY + DROP），用于证明单遍不足以收敛。"""
    if dst.exists():
        dst.unlink()
    con = duckdb.connect()
    try:
        con.execute(f"ATTACH '{src.as_posix()}' AS src (READ_ONLY)")
        con.execute(f"ATTACH '{dst.as_posix()}' AS dst")
        con.execute("COPY FROM DATABASE src TO dst")
        for name in compact._DROP_INDEXES:
            con.execute(f"DROP INDEX IF EXISTS dst.main.{name}")
        con.execute("DETACH dst")
        con.execute("DETACH src")
    finally:
        con.close()
    return dst


def _index_names(path: Path) -> set:
    con = duckdb.connect(str(path), read_only=True)
    try:
        return {r[0] for r in con.execute(
            "SELECT index_name FROM duckdb_indexes()").fetchall()}
    finally:
        con.close()


def _row_count(path: Path, table: str) -> int:
    con = duckdb.connect(str(path), read_only=True)
    try:
        return con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    finally:
        con.close()


def test_loop_reaches_convergence_on_small_db(tmp_path):
    """循环 helper：单遍留高 free → 循环多跑一轮 → 最终产物干净且行数一致。"""
    src = tmp_path / "stock_system.duckdb"
    _build_small_db(src)

    # 1) 单遍（旧行为）：证明 DROP 索引后产物里确实还残留大量 free 块。
    naive = _naive_single_pass(src, tmp_path / "naive_single_pass.duckdb")
    naive_free = compact._read_free_pct(naive)

    # 2) 循环（新行为）。
    final, passes, final_free = compact._run_compaction_loop(
        src, tmp_path, log=lambda *_: None)

    # 最终产物存在 + 冗余索引已移除 + 关键表行数与源库一致。
    assert final is not None and final.exists(), "循环未产出最终产物"
    assert "idx_kline_symbol" not in _index_names(final), "idx_kline_symbol 未移除"
    assert "idx_kline_date" not in _index_names(final), "idx_kline_date 未移除"
    assert _row_count(final, "daily_kline") == _row_count(src, "daily_kline")
    assert _row_count(final, "adjust_factor") == _row_count(src, "adjust_factor")

    # 承重：单遍 free_pct 仍高于目标（实测 ≈51%）→ 循环**必须**至少再多跑一轮，
    # 且收敛后 free_pct 必须达标。删掉循环逻辑则此块必红。
    if naive_free is not None and naive_free > compact._FREE_PCT_TARGET:
        assert passes >= 2, (
            f"单遍 free_pct={naive_free}% 仍偏高，循环却只跑了 {passes} 轮")
        assert final_free is not None and final_free <= compact._FREE_PCT_TARGET, (
            f"循环收敛后 free_pct={final_free}% 仍高于目标 {compact._FREE_PCT_TARGET}%")

    # 任务要求的不变式：跑 1 轮 ⇒ 已达标；否则轮数不超上限。
    if passes == 1:
        assert final_free is not None and final_free <= compact._FREE_PCT_TARGET
    else:
        assert passes <= compact._MAX_PASSES


def test_loop_terminates_on_empty_db(tmp_path):
    """退化情形：空库（total_blocks=0 → free_pct 未知）也必须能终止、不超上限。"""
    src = tmp_path / "empty.duckdb"
    con = duckdb.connect(str(src))
    con.execute("CREATE TABLE only_table(a INTEGER)")
    con.close()

    final, passes, final_free = compact._run_compaction_loop(
        src, tmp_path, log=lambda *_: None)

    assert final is not None and final.exists()
    assert 1 <= passes <= compact._MAX_PASSES
    assert _row_count(final, "only_table") == 0
