"""库健康守卫（任务 M9）。

两组守护，分别针对 2026-09-30 库瘦身的两条不变式：

(a) **禁止重建 daily_kline 冗余二级索引**
    `database.py::_ensure_tables` 在每个写入路径都会被调用；它原先在本文件所
    在的库里 `CREATE INDEX idx_kline_symbol / idx_kline_date`（合计 ~143 MB，
    占库 ~15%）。二者 is_unique=False、算子树删前删后完全一致（DuckDB 1.5.4
    扫描从不使用二级 ART 索引），已删除。若哪天有人手贱加回来，本守卫报红。

(b) **zone-map / pushdown 完整性哨兵**
    本库 daily_kline 的行组 zone-map 曾因多次整表重写而失配，导致
    `filter_pushdown` 把 `WHERE symbol = ?` 下推成整块跳过、静默丢行（详见
    `data/database.py` 模块内故障背景注释）。库重建后 zone-map 应已刷新。
    本哨兵对活库取 ≥5 个 symbol，比较「pushdown 启用 vs 禁用」的计数是否相等，
    且每个计数必须 > 0（防「两边都是 0 所以相等」的假绿）。

设计要点：
  * 两组判定逻辑都抽成**纯函数**，另配**证伪力测试**用构造输入证明它们真能报红
    （避免「恒真橡皮图章」）。
  * 活库测试**精确识别 DuckDB 独占异常后 skip**（沿用仓库既有文案），
    绝不用 `except Exception: skip`（那会连真正的断言/配置错误一起吞掉）。
"""
import sys
from pathlib import Path

import duckdb
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import config  # noqa: E402
import data.database as dbmod  # noqa: E402


# ────────────────────────── 纯函数（可证伪的核心逻辑） ──────────────────────────

#: 已废弃、不得再出现在库里的 daily_kline 二级索引
_FORBIDDEN_KLINE_INDEXES = ("idx_kline_symbol", "idx_kline_date")

#: 应继续保留的代表性二级索引（用于确认「库确实建好了」而非空库假绿）
_RETAINED_INDEXES = ("idx_ff_symbol", "idx_xdxr_symbol")


def find_kline_secondary_indexes(index_names) -> list:
    """返回其中属于「已废弃的 daily_kline 二级索引」的名字（空列表 = 干净）。"""
    names = set(index_names)
    return [n for n in _FORBIDDEN_KLINE_INDEXES if n in names]


def compare_pushdown_counts(rows_a, rows_b) -> list:
    """比较两组 ``(symbol, count)``，返回不一致 symbol 的描述列表（空 = 一致）。

    用于「pushdown 启用 vs 禁用」对照：调用方保证两组 symbol 集合相同；
    本函数同时覆盖「值不相等」与「某组缺该 symbol」两种情况。
    """
    la = {s: c for s, c in rows_a}
    lb = {s: c for s, c in rows_b}
    problems = []
    for sym in sorted(set(la) | set(lb)):
        if la.get(sym) != lb.get(sym):
            problems.append(
                f"{sym}: pushdown={la.get(sym)} 无pushdown={lb.get(sym)}")
    return problems


def find_zero_count_symbols(rows) -> list:
    """返回计数为 0 / 缺失的 symbol（样本无效，不能用来证明「一致」）。"""
    return [s for s, c in rows if not c or c <= 0]


# ────────────────────────── 连接工具（精确识别库独占） ──────────────────────────

# 库被独占时的错误文案特征（DuckDB 单写者模型 / Windows 文件锁）
_LOCK_HINTS = ("could not set lock", "conflicting lock", "being used by another process",
               "winerror 32", "另一个程序正在使用此文件")


def _connect_live_or_skip():
    """打开活库（**读写**，与进程内其它连接同配置）；被应用独占时 skip。

    ⚠️ 必须读写打开：同一进程内若已有读写连接（app/其它用例均走
    ``get_connection(read_only=False)``），再开**只读**连接会抛
    ``ConnectionException: different configuration``（本仓库约定见
    test_score_split.py::test_compute_composite_ranking_runs 的注释）。
    读写连接之间可共存，故统一读写。

    🔴 只识别锁异常，绝不写成 ``except Exception: skip``。
    """
    try:
        return duckdb.connect(str(config.DB_PATH), read_only=False)
    except (duckdb.IOException, OSError) as exc:
        msg = str(exc).lower()
        if any(h in msg for h in _LOCK_HINTS):
            pytest.skip(f"DuckDB 被其它进程独占（应用可能正在运行），跳过：{exc}")
        raise


def _index_names(con) -> list:
    return [r[0] for r in con.execute(
        "SELECT index_name FROM duckdb_indexes()").fetchall()]


# ────────────────────────── 守卫 (a)：禁止重建 kline 二级索引 ──────────────────────────

def test_ensure_tables_creates_no_kline_secondary_index(tmp_path):
    """_ensure_tables 在空库上**不得**创建 idx_kline_symbol / idx_kline_date。"""
    db = tmp_path / "empty.duckdb"
    con = duckdb.connect(str(db))
    try:
        dbmod._ensure_tables(con)
        names = _index_names(con)
    finally:
        con.close()

    # 判别性：库确实被建好了 —— 否则「表都没建出来」也会让本用例假绿
    for good in _RETAINED_INDEXES:
        assert good in names, (
            f"_ensure_tables 应仍然创建 {good}（证明库确实建好）；实际索引: {names}")

    bad = find_kline_secondary_indexes(names)
    assert bad == [], f"daily_kline 不应再有二级索引，却存在: {bad}"


def test_kline_index_guard_detection_is_load_bearing(tmp_path):
    """证伪力：真在库里 CREATE INDEX idx_kline_symbol → 同一检测路径必须报红。"""
    # 纯函数层：一致输入 → 空；含废弃索引 → 报出
    assert find_kline_secondary_indexes(list(_RETAINED_INDEXES)) == []
    assert find_kline_secondary_indexes(
        ["idx_kline_symbol", "idx_ff_symbol"]) == ["idx_kline_symbol"]
    assert set(find_kline_secondary_indexes(
        ["idx_kline_symbol", "idx_kline_date", "idx_xdxr_symbol"])) == set(
            _FORBIDDEN_KLINE_INDEXES)

    # 端到端层：用真实 _ensure_tables 输出 + 手工把索引造回来
    db = tmp_path / "bad.duckdb"
    con = duckdb.connect(str(db))
    try:
        dbmod._ensure_tables(con)
        con.execute("CREATE INDEX idx_kline_symbol ON daily_kline(symbol)")
        names = _index_names(con)
    finally:
        con.close()
    assert find_kline_secondary_indexes(names) == ["idx_kline_symbol"], (
        "把废弃索引造回来后守卫必须报红（否则是橡皮图章）")


# ────────────────────────── 守卫 (b)：zone-map / pushdown 完整性 ──────────────────────────

_LIVE_SYMBOL_COUNT = 5


def test_pushdown_zone_map_integrity_on_live_db():
    """活库：pushdown 启用与禁用的行数必须逐 symbol 相等，且都 > 0。"""
    con_on = _connect_live_or_skip()   # pushdown 启用（默认连接）
    con_off = _connect_live_or_skip()  # pushdown 禁用
    try:
        con_off.execute("SET disabled_optimizers='filter_pushdown'")
        syms = [r[0] for r in con_on.execute(
            "SELECT symbol FROM daily_kline WHERE symbol IS NOT NULL "
            "GROUP BY symbol ORDER BY symbol LIMIT ?", [_LIVE_SYMBOL_COUNT]).fetchall()]
        assert len(syms) >= _LIVE_SYMBOL_COUNT, f"活库 daily_kline 样本不足: {syms}"

        a = [(s, con_on.execute(
            "SELECT COUNT(*) FROM daily_kline WHERE symbol=?", [s]).fetchone()[0])
            for s in syms]
        b = [(s, con_off.execute(
            "SELECT COUNT(*) FROM daily_kline WHERE symbol=?", [s]).fetchone()[0])
            for s in syms]
    finally:
        con_on.close()
        con_off.close()

    # 判别性：每个 symbol 计数 > 0，防「两边都是 0 所以相等」的假绿
    zeros = find_zero_count_symbols(a)
    assert zeros == [], f"样本 symbol 计数为 0，无效样本: {zeros}"

    problems = compare_pushdown_counts(a, b)
    assert problems == [], f"pushdown 启用/禁用行数不一致（zone-map 故障复发?）: {problems}"


def test_pushdown_compare_is_load_bearing():
    """证伪力：构造不一致输入 → 比较函数必须报红；并证明 0 计数会被识别。"""
    good = [("600000", 100), ("000001", 50)]
    assert compare_pushdown_counts(good, list(good)) == []

    # 值不一致
    bad = compare_pushdown_counts(good, [("600000", 99), ("000001", 50)])
    assert bad and "600000" in bad[0], bad
    # 缺 symbol 也算不一致
    bad2 = compare_pushdown_counts(good, [("600000", 100)])
    assert bad2, bad2

    # 0 / 缺失计数会被单独识别
    assert find_zero_count_symbols([("600000", 0), ("000001", 5)]) == ["600000"]
    assert find_zero_count_symbols([("600000", None)]) == ["600000"]
    assert find_zero_count_symbols(good) == []
