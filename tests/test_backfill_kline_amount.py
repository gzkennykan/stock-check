"""``tools/backfill_kline_amount.py`` 的可证伪测试（纯逻辑 + 端到端）。

本文件**不联网、不碰生产库**：每个端到端用例都在 ``tmp_path`` 下自建**合成小库**，
``.day`` 读取用**注入的假读取器**（``day_reader``），绝不真读 vipdoc、绝不开生产库。

🔴 证伪力映射（把被测实现改坏，下列断言必变红）
------------------------------------------------
* 让 ``build_updates`` 对 NaN / ``<= 0`` 的 amount 也返回 updates（不守卫）
    → ``test_build_updates_nan_and_nonpositive`` 变红。
* 让 ``build_updates`` 在 ``.day`` 缺该日时猜测 / 跳过而非计入 unresolved
    → ``test_build_updates_missing_day``、``test_build_updates_symbol_absent`` 变红。
* 让 ``write_updates`` 顺手改 ``source`` / ``open`` / ``updated_at``
    → ``test_end_to_end_clears_nulls_and_preserves_columns`` 变红（逐列比对不等）。
* 让 ``backfill`` 第二遍仍产生更新（幂等失效）
    → ``test_idempotent_second_run_zero_updates`` 变红。
* 让 ``undo_from_file`` 不生效
    → ``test_undo_restores_nulls`` 变红。
* 去掉写后自检里的 ``trim()`` 全扫兜底（``rewrite_one_by_one``）
    → ``test_selfcheck_trim_fallback_handles_padded_symbol`` 变红（带空格 symbol 的行仍 NULL）。
* 去掉 undo 的 trim() 全扫兜底
    → ``test_undo_batch_and_fallback_handles_padded_symbol`` 变红。
* 把 ``backfill`` 的 dry_run 分支改回恒返回 0
    → ``test_dry_run_returns_4_when_unresolved`` 变红。
* 让 ``group_null_keys`` 不去重 / 不分组
    → ``test_group_null_keys`` 变红。
"""
from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

import duckdb
import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import tools.backfill_kline_amount as bf  # noqa: E402


def _d(y: int, m: int, dd: int) -> date:
    return date(y, m, dd)


# ───────────────────────── 合成小库 / 假读取器 ─────────────────────────

def _make_conn(tmp_path) -> duckdb.DuckDBPyConnection:
    """在 tmp_path 建一个含 daily_kline 的合成小库（绝不碰生产库）。"""
    con = duckdb.connect(str(tmp_path / "synth.duckdb"))
    con.execute("""
        CREATE TABLE daily_kline (
            symbol      VARCHAR(10) NOT NULL,
            trade_date  DATE        NOT NULL,
            open        DOUBLE,
            high        DOUBLE,
            low         DOUBLE,
            close       DOUBLE,
            volume      DOUBLE,
            amount      DOUBLE,
            source      VARCHAR(20) DEFAULT 'akshare',
            updated_at  TIMESTAMP   DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (symbol, trade_date)
        )
    """)
    return con


def _seed(con, rows) -> None:
    """rows: ``[(symbol, date, amount)]``；amount=None 表示待回填的 NULL。"""
    con.executemany(
        "INSERT INTO daily_kline "
        "(symbol, trade_date, open, high, low, close, volume, amount, source) "
        "VALUES (?, ?, 1.0, 1.0, 1.0, 1.0, 100, ?, 'akshare')",
        [(s, d, a) for s, d, a in rows])


def _make_reader(table):
    """table: ``{symbol: {date_str: amount}}`` → 假 ``day_reader``。

    返回的 DataFrame 与 ``parse_day_file`` 同形：``DatetimeIndex``（trade_date）+ ``amount`` 列。
    """
    def _read(symbol):
        m = table.get(symbol)
        if m is None:
            return None
        return pd.DataFrame({"amount": list(m.values())},
                            index=pd.to_datetime(list(m.keys())))
    return _read


def _snapshot(con):
    """快照「除 amount 外的所有列」，用于逐列比对未改动。"""
    return con.execute(
        "SELECT symbol, trade_date, open, high, low, close, volume, source, updated_at "
        "FROM daily_kline ORDER BY symbol, trade_date").fetchall()


# ───────────────────────── 1. 纯逻辑 ─────────────────────────

def test_group_null_keys():
    r"""分组、去重、按日期升序：``[(a,d2),(b,d1),(a,d1),(a,d2)]`` → ``{a:[d1,d2], b:[d1]}``。"""
    d1, d2 = _d(2026, 9, 15), _d(2026, 9, 16)
    got = bf.group_null_keys([("600000", d2), ("000001", d1),
                              ("600000", d1), ("600000", d2)])
    assert got == {"600000": [d1, d2], "000001": [d1]}, got


def _day_df(dates, amounts):
    return pd.DataFrame({"amount": amounts}, index=pd.to_datetime(dates))


def test_build_updates_normal():
    """正常：3 个待填日，.day 里都有有效 amount → 全部进 updates（值为 float）。"""
    ups, un = bf.build_updates(
        "600000", [_d(2026, 9, 15), _d(2026, 9, 16)],
        _day_df(["2026-09-15", "2026-09-16"], [1.0e9, 2.0e9]))
    assert un == []
    assert ups == [("600000", _d(2026, 9, 15), 1.0e9),
                   ("600000", _d(2026, 9, 16), 2.0e9)]


def test_build_updates_missing_day():
    """该股有 .day，但缺其中一个交易日 → 该日进 unresolved，另一日进 updates。"""
    ups, un = bf.build_updates(
        "600000", [_d(2026, 9, 15), _d(2026, 9, 16)],
        _day_df(["2026-09-16"], [2.0e9]))
    assert ups == [("600000", _d(2026, 9, 16), 2.0e9)]
    assert un == [_d(2026, 9, 15)], "缺该日必须进 unresolved，不得猜测"


def test_build_updates_symbol_absent():
    """该股整体缺 .day（None / 空）→ 全部 needed_dates 进 unresolved。"""
    needed = [_d(2026, 9, 15), _d(2026, 9, 16)]
    ups, un = bf.build_updates("000001", needed, None)
    assert ups == [] and un == needed
    ups2, un2 = bf.build_updates("000001", needed, pd.DataFrame())
    assert ups2 == [] and un2 == needed


def test_build_updates_nan_and_nonpositive():
    """amount 为 NaN / 0 / 负数 → 计入 unresolved，不得写入。"""
    ups, un = bf.build_updates(
        "000001", [_d(2026, 9, 15), _d(2026, 9, 16), _d(2026, 9, 17)],
        _day_df(["2026-09-15", "2026-09-16", "2026-09-17"], [float("nan"), 0.0, -5.0]))
    assert ups == [], f"NaN/0/负数都不得写入，实际 {ups}"
    assert un == [_d(2026, 9, 15), _d(2026, 9, 16), _d(2026, 9, 17)]


# ───────────────────────── 2. 端到端（合成库 + 假读取器） ─────────────────────────

def _seed_and_run(tmp_path, undo_name="undo.json"):
    con = _make_conn(tmp_path)
    _seed(con, [
        ("600000", _d(2026, 9, 15), None),   # 待回填
        ("600000", _d(2026, 9, 16), None),   # 待回填
        ("000001", _d(2026, 9, 15), None),   # 待回填
        ("000001", _d(2026, 9, 14), 9.9e7),  # 已有值：不得被改动
    ])
    reader = _make_reader({
        "600000": {"2026-09-15": 111.0, "2026-09-16": 222.0},
        "000001": {"2026-09-15": 333.0},
    })
    undo_path = tmp_path / undo_name
    result = bf.backfill(con, reader, undo_path=undo_path)
    return con, result, undo_path


def test_end_to_end_clears_nulls_and_preserves_columns(tmp_path):
    """端到端：NULL 归零；且 ``open/source/updated_at`` 等**逐列未被改动**。"""
    con = _make_conn(tmp_path)
    _seed(con, [
        ("600000", _d(2026, 9, 15), None),
        ("600000", _d(2026, 9, 16), None),
        ("000001", _d(2026, 9, 15), None),
        ("000001", _d(2026, 9, 14), 9.9e7),
    ])
    before = _snapshot(con)

    reader = _make_reader({
        "600000": {"2026-09-15": 111.0, "2026-09-16": 222.0},
        "000001": {"2026-09-15": 333.0},
    })
    result = bf.backfill(con, reader, undo_path=tmp_path / "undo.json")

    assert bf.count_nulls(con) == 0, "回填后全表 NULL 必须归零"
    assert result["updated_rows"] == 3 and result["planned_rows"] == 3
    assert result["retcode"] == bf.EXIT_OK
    # 除 amount 外的列逐行比对不变（source / open / updated_at 都不许动）
    assert _snapshot(con) == before, "除 amount 外的列被改动了（不许碰 source/open/updated_at）"
    # 原有非 NULL 值保持原样
    assert con.execute(
        "SELECT amount FROM daily_kline WHERE symbol='000001' AND trade_date=DATE '2026-09-14'"
    ).fetchone()[0] == 9.9e7
    # 新写入的值正确
    assert con.execute(
        "SELECT amount FROM daily_kline WHERE symbol='600000' AND trade_date=DATE '2026-09-16'"
    ).fetchone()[0] == 222.0
    con.close()


def test_idempotent_second_run_zero_updates(tmp_path):
    """幂等：第一遍清空 NULL，第二遍零更新、NULL 仍为 0。"""
    con, result1, undo_path = _seed_and_run(tmp_path)
    assert result1["updated_rows"] == 3 and bf.count_nulls(con) == 0

    result2 = bf.backfill(con, _make_reader({}), undo_path=tmp_path / "undo2.json")
    assert result2["planned_rows"] == 0 and result2["updated_rows"] == 0
    assert bf.count_nulls(con) == 0, "第二遍不得再产生 NULL"
    con.close()


def test_dry_run_writes_nothing(tmp_path):
    """--dry-run：报告计划数，但库内 NULL 不变、不写 undo；全部可解析 → 退出码 0。"""
    con = _make_conn(tmp_path)
    _seed(con, [("600000", _d(2026, 9, 15), None), ("600000", _d(2026, 9, 16), None)])
    reader = _make_reader({"600000": {"2026-09-15": 1.0, "2026-09-16": 2.0}})

    result = bf.backfill(con, reader, dry_run=True, undo_path=tmp_path / "undo.json")

    assert result["planned_rows"] == 2 and result["updated_rows"] == 0
    assert bf.count_nulls(con) == 2, "dry-run 不得写库"
    assert result["undo_path"] is None, "dry-run 不得写 undo 文件"
    assert result["unresolved"] == []
    assert result["retcode"] == bf.EXIT_OK, "unresolved 为空时 dry-run 退出码应为 0"
    con.close()


def test_dry_run_returns_4_when_unresolved(tmp_path):
    """--dry-run 退出码语义对齐 --check：`unresolved` 非空（.day 缺该日）→ 退出码 4。

    证伪点：把 backfill 的 dry_run 分支改回恒返回 0 → 本用例变红。
    """
    con = _make_conn(tmp_path)
    _seed(con, [("600000", _d(2026, 9, 15), None)])
    reader = _make_reader({})   # 该股整体缺 .day → 全部 unresolved

    result = bf.backfill(con, reader, dry_run=True, undo_path=tmp_path / "undo.json")

    assert result["unresolved"] == [("600000", "2026-09-15")]
    assert result["retcode"] == bf.EXIT_NULLS, "有 unresolved 时 dry-run 应返回 4"
    assert bf.count_nulls(con) == 1, "dry-run 仍不得写库"
    con.close()


def test_undo_restores_nulls(tmp_path):
    """--undo：按登记的键把 amount 置回 NULL（回滚生效）。"""
    con, result, undo_path = _seed_and_run(tmp_path)
    assert bf.count_nulls(con) == 0
    assert Path(result["undo_path"]) == undo_path and undo_path.exists()

    n = bf.undo_from_file(con, undo_path)
    assert n == 3
    assert bf.count_nulls(con) == 3, "undo 后应恢复为回填前的 3 行 NULL"
    con.close()


def test_selfcheck_trim_fallback_handles_padded_symbol(tmp_path):
    """写后自检的 trim() 全扫兜底：库内 symbol 带空格时，批量 UPDATE 会漏行，兜底必须补上。

    人为把库内 symbol 存成 ``' 600000'``（带前导空格）→ ``daily_kline.symbol = f.symbol``
    的批量 UPDATE 匹配不到 → 该行仍 NULL → 触发 ``rewrite_one_by_one``（``trim(symbol)=?``
    全扫）补做 → NULL 归零。证伪点：去掉 trim() 兜底 → NULL 仍为 1 → 断言变红。
    """
    con = _make_conn(tmp_path)
    con.execute(
        "INSERT INTO daily_kline "
        "(symbol, trade_date, open, high, low, close, volume, amount, source) "
        "VALUES (' 600000', DATE '2026-09-15', 1.0, 1.0, 1.0, 1.0, 100, NULL, 'akshare')")
    reader = _make_reader({"600000": {"2026-09-15": 42.0}})
    before = _snapshot(con)

    result = bf.backfill(con, reader, undo_path=tmp_path / "undo.json")

    assert result["retcode"] == bf.EXIT_OK
    assert bf.count_nulls(con) == 0, "trim() 兜底未补上带空格 symbol 的行"
    assert _snapshot(con) == before, "兜底补做只许改 amount，不得动其它列"
    assert con.execute("SELECT amount FROM daily_kline").fetchone()[0] == 42.0
    con.close()


def test_undo_batch_and_fallback_handles_padded_symbol(tmp_path):
    """undo 的批量路径 + trim() 全扫兜底：带空格 symbol 的键也能被置回 NULL。

    库内 symbol 存成 ``' 600000'``（带前导空格）→ 批量 ``UPDATE ... FROM`` 匹配不到
    → 自检（``trim(d.symbol)=u.symbol``）发现该键仍非 NULL → trim() 兜底补做 → 置回 NULL。
    证伪点：去掉 undo 的 trim() 兜底 → 该行 amount 仍为 42.0 → 断言变红。
    """
    con = _make_conn(tmp_path)
    con.execute(
        "INSERT INTO daily_kline "
        "(symbol, trade_date, open, high, low, close, volume, amount, source) "
        "VALUES (' 600000', DATE '2026-09-15', 1.0, 1.0, 1.0, 1.0, 100, 42.0, 'akshare')")
    undo = tmp_path / "undo.json"
    undo.write_text(json.dumps({"keys": [["600000", "2026-09-15"]]}), encoding="utf-8")

    n = bf.undo_from_file(con, undo)

    assert n == 1
    assert con.execute(
        "SELECT amount FROM daily_kline WHERE trim(symbol) = '600000'").fetchone()[0] is None, \
        "undo 的 trim() 兜底未把带空格 symbol 的行置回 NULL"
    con.close()
