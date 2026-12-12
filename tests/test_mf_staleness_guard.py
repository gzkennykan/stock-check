"""`tools/daily_picks._mf_extreme_set` 的守卫：**绝不静默使用陈旧数据**。

## 缺陷 B（2026-12-12 复核发现）
`mf_strength_daily` 与 `fund_flow_daily_tx` 的 `max(trade_date)` 都停在 **2026-11-20**，
且在 `check_data_freshness` 里被登记为 `CATEGORY_INTERNAL`（只展示、不报警）。
旧实现用 ``MAX(trade_date) <= day`` 取「最近可用的一天」，于是当信号日是 2026-12-12 时，
它会**拿 3 周前的全市场分位阈值去过滤今天的候选** —— 不报错、不跳过，
日志上还写着「去极端主力流入 N（剔 M）」，看起来完全正常。

因子分位是**横截面**量，阈值随当日全市场分布漂移，隔 3 周的阈值对今天没有意义。

## 🔴 证伪力
* 把 SQL 改回 ``MAX(trade_date) <= day`` → `test_stale_data_is_refused_not_reused` 立即变红
  （它会拿 11-20 的数据算出非空集合，而不是拒绝）。
* 把返回值改回裸 ``set``（丢掉原因）→ `test_skip_reason_is_returned` 变红。
* 把「<100 只」门槛去掉 → `test_too_few_symbols_is_refused` 变红。
"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import duckdb
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tools.daily_picks import _mf_extreme_set


def _mk_conn(rows: list[tuple]) -> duckdb.DuckDBPyConnection:
    """rows: (symbol, trade_date, mf_strength)"""
    con = duckdb.connect(":memory:")
    con.execute(
        "CREATE TABLE mf_strength_daily(trade_date DATE, symbol VARCHAR, "
        "mf_strength DOUBLE, amount DOUBLE, PRIMARY KEY (trade_date, symbol))"
    )
    for sym, d, v in rows:
        con.execute("INSERT INTO mf_strength_daily VALUES (?, ?, ?, 1.0)", [d, sym, v])
    return con


def _rows_for(day: str, n: int = 150, base: float = 0.0) -> list[tuple]:
    return [(f"S{i:04d}", day, base + i / 1000.0) for i in range(n)]


def test_same_day_returns_extreme_set():
    """信号日当天有数据 → 返回 ≥90 分位的集合，且原因为空。"""
    con = _mk_conn(_rows_for("2026-12-12"))
    try:
        ext, why = _mf_extreme_set(con, date(2026, 12, 12))
    finally:
        con.close()
    assert why == "", f"正常情况不应有跳过原因: {why}"
    assert len(ext) > 0
    # 150 只、90 分位 ⇒ 约 15 只
    assert 10 <= len(ext) <= 20, len(ext)
    # 必须是最大的那批
    assert "S0149" in ext and "S0000" not in ext


def test_stale_data_is_refused_not_reused():
    """🔴 缺陷 B 本体：表里只有 11-20、信号日 12-12 → 必须**拒绝**，不得复用。

    证伪点：把 SQL 改回 `MAX(trade_date) <= day` → 本条立即变红
    （旧实现会拿 11-20 的数据算出非空集合，且原因为空）。
    """
    con = _mk_conn(_rows_for("2026-11-20"))
    try:
        ext, why = _mf_extreme_set(con, date(2026, 12, 12))
    finally:
        con.close()
    assert ext == set(), f"陈旧数据被复用了！剔除了 {len(ext)} 只"
    assert why, "跳过必须给出原因，不能静默"
    assert "2026-11-20" in why, f"原因里必须点明表内最新日期: {why}"
    assert "陈旧" in why, f"原因必须点明这是陈旧数据: {why}"


def test_empty_table_is_refused():
    """表空 → 拒绝，并说明是空表（与「陈旧」区分开）。"""
    con = _mk_conn([])
    try:
        ext, why = _mf_extreme_set(con, date(2026, 12, 12))
    finally:
        con.close()
    assert ext == set()
    assert "空表" in why, why


def test_too_few_symbols_is_refused():
    """当日不足 100 只 → 拒绝：分位口径要求全市场，小样本阈值会剧烈摆动。"""
    con = _mk_conn(_rows_for("2026-12-12", n=50))
    try:
        ext, why = _mf_extreme_set(con, date(2026, 12, 12))
    finally:
        con.close()
    assert ext == set()
    assert "不足" in why or "<100" in why, why


def test_missing_table_does_not_raise():
    """表不存在时不得抛异常（可选过滤器不该拖垮每日清单），但必须说明原因。"""
    con = duckdb.connect(":memory:")
    try:
        ext, why = _mf_extreme_set(con, date(2026, 12, 12))
    finally:
        con.close()
    assert ext == set()
    assert why, "表不可用也必须给出原因"


def test_skip_reason_is_returned():
    """返回值必须是 ``(set, reason)`` 二元组 —— 调用方靠它打印跳过原因。

    证伪点：改回裸 ``set`` → 本条变红。
    """
    con = _mk_conn(_rows_for("2026-12-12"))
    try:
        out = _mf_extreme_set(con, date(2026, 12, 12))
    finally:
        con.close()
    assert isinstance(out, tuple) and len(out) == 2, \
        f"必须返回 (set, reason)，实得 {type(out)}"
    ext, why = out
    assert isinstance(ext, set)
    assert isinstance(why, str)


def test_future_data_is_not_used_for_past_signal_day():
    """信号日早于表内最新日 → 同样拒绝（不得拿未来的横截面去过滤过去的信号）。"""
    con = _mk_conn(_rows_for("2026-12-12"))
    try:
        ext, why = _mf_extreme_set(con, date(2026, 12, 1))
    finally:
        con.close()
    assert ext == set(), f"用未来数据过滤了过去信号日！剔除了 {len(ext)} 只"
    assert why, "跳过必须给出原因"


def test_null_mf_strength_rows_are_ignored():
    """mf_strength 为 NULL 的行不参与分位计算，但只要有效行够多就照常返回。"""
    rows = _rows_for("2026-12-12", n=150)
    rows.append(("S9999", "2026-12-12", None))
    con = _mk_conn(rows)
    try:
        ext, why = _mf_extreme_set(con, date(2026, 12, 12))
    finally:
        con.close()
    assert why == ""
    assert "S9999" not in ext


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
