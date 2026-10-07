"""守卫(d)：``insert_fund_flow_snapshot`` 拒绝写入「整日与前一交易日完全相同」的陈旧快照。

全部用例使用**临时 DuckDB 文件**并通过 monkeypatch 替换 ``data.database.get_connection``，
**绝不触碰生产库**。

🔴 证伪力映射（把实现改坏，下列断言必变红）
------------------------------------------------
* 让 ``_reject_stale_snapshot`` 直接 return（去掉守卫(d)）
    → ``test_stale_copy_is_rejected``、``test_force_does_not_bypass_stale_guard`` 变红。
* 让守卫(d) 只按「任一只相同」判（不看整体比例）
    → ``test_below_fraction_threshold_is_accepted`` 变红。
* 把最小可比数阈值调成 0（证据不足也判）
    → ``test_too_little_evidence_is_accepted`` 变红。
* 过度拦截（把真实新的一天也拒了）
    → ``test_genuine_new_day_is_accepted``、``test_first_snapshot_without_baseline_is_accepted`` 变红。
* 写侧守卫常量与读侧哨兵常量不同步
    → ``test_cross_module_constants_match`` 变红。
"""
from __future__ import annotations

import sys
from pathlib import Path

import duckdb
import pandas as pd
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import data.database as db                    # noqa: E402
import data.fund_flow as ff                   # noqa: E402
import tools.check_data_freshness as fresh    # noqa: E402


class _NoCloseConn:
    """包一层，使被测函数的 ``conn.close()`` 变 no-op，从而复用同一临时库连接。"""

    def __init__(self, con):
        self._con = con

    def __getattr__(self, name):
        return getattr(self._con, name)

    def close(self):        # noqa: D401 - 故意不关闭底层连接
        pass


@pytest.fixture()
def temp_db(tmp_path, monkeypatch):
    con = duckdb.connect(str(tmp_path / "stale.duckdb"))
    db._ensure_tables(con)                     # 建出 daily_kline / fund_flow_daily 等
    monkeypatch.setattr(db, "get_connection", lambda: _NoCloseConn(con))
    yield con
    con.close()


_N = 150            # 明显超过 STALE_MIN_COMPARABLE=100


def _codes(n=_N, start=0):
    return [f"{i:06d}" for i in range(start, start + n)]


def _snapshot_df(codes):
    """构造一批带 7 个值字段 + ``code`` 的快照（列名与真实抓取输出一致）。"""
    n = len(codes)
    return pd.DataFrame({
        "code": list(codes),
        "price": [10.0] * n,
        "pct_change": [1.0] * n,
        "turnover_rate": [2.0] * n,
        "capital_inflow": [3.0] * n,
        "capital_outflow": [4.0] * n,
        "main_capital": [5.0] * n,          # 写入时被 rename 为 main_net
        "turnover": [6.0] * n,
    })


def _seed_trading_days(con, days):
    """守卫(a) 要求每个写入日期都存在于 daily_kline。"""
    for d in days:
        con.execute(
            "INSERT INTO daily_kline (symbol, trade_date, close) VALUES ('000001', ?, 1.0)",
            [d])


def _count(con, day):
    return con.execute(
        f"SELECT COUNT(*) FROM fund_flow_daily WHERE trade_date = DATE '{day}'"
    ).fetchone()[0]


def test_stale_copy_is_rejected(temp_db):
    """整日陈旧副本 → 抛 StaleSnapshotError（且是 ValueError），点名两日，且 T 一行不写。"""
    con = temp_db
    P, T = "2026-09-29", "2026-09-30"
    _seed_trading_days(con, [P, T])
    codes = _codes()
    assert db.insert_fund_flow_snapshot(_snapshot_df(codes), trade_date=P) == _N

    with pytest.raises(db.StaleSnapshotError) as ei:
        db.insert_fund_flow_snapshot(_snapshot_df(codes), trade_date=T)

    assert isinstance(ei.value, ValueError)
    assert issubclass(db.StaleSnapshotError, ValueError)
    msg = str(ei.value)
    assert P in msg and T in msg
    assert _count(con, T) == 0


def test_genuine_new_day_is_accepted(temp_db):
    """防误杀：真实新的一天（哪怕只扰动一个字段）必须仍能写入。"""
    con = temp_db
    P, T = "2026-09-29", "2026-09-30"
    _seed_trading_days(con, [P, T])
    codes = _codes()
    db.insert_fund_flow_snapshot(_snapshot_df(codes), trade_date=P)

    df = _snapshot_df(codes)
    df["price"] = df["price"] * 1.01            # 仅扰动 price
    n = db.insert_fund_flow_snapshot(df, trade_date=T)

    assert n == _N
    assert _count(con, T) == _N


def test_first_snapshot_without_baseline_is_accepted(temp_db):
    """首个快照（库内无更早日期）→ 无基线，不得被拦。"""
    con = temp_db
    T = "2026-09-30"
    _seed_trading_days(con, [T])
    n = db.insert_fund_flow_snapshot(_snapshot_df(_codes()), trade_date=T)
    assert n == _N
    assert _count(con, T) == _N


def test_too_little_evidence_is_accepted(temp_db):
    """共同个股 < STALE_MIN_COMPARABLE(100) → 证据不足，放行（不得误杀）。"""
    con = temp_db
    P, T = "2026-09-29", "2026-09-30"
    _seed_trading_days(con, [P, T])
    codes = _codes(3)                           # 仅 3 只
    db.insert_fund_flow_snapshot(_snapshot_df(codes), trade_date=P)
    n = db.insert_fund_flow_snapshot(_snapshot_df(codes), trade_date=T)
    assert n == 3
    assert _count(con, T) == 3


def test_below_fraction_threshold_is_accepted(temp_db):
    """守卫只看**比例**：200 只里 100 只相同（50% < 90%）→ 放行（不得按任一单只判）。"""
    con = temp_db
    P, T = "2026-09-29", "2026-09-30"
    _seed_trading_days(con, [P, T])
    codes = _codes(200)
    db.insert_fund_flow_snapshot(_snapshot_df(codes), trade_date=P)

    df = _snapshot_df(codes)
    df.loc[:99, "price"] = df.loc[:99, "price"] * 1.01     # 前 100 只扰动，后 100 只与 P 相同
    n = db.insert_fund_flow_snapshot(df, trade_date=T)

    assert n == 200
    assert _count(con, T) == 200


def test_force_does_not_bypass_stale_guard(temp_db, monkeypatch):
    """上层承重 + 不放水：``force=True`` 也不得绕过守卫(d)。

    写入被守卫拦截时，``sync_fund_flow_snapshot`` 必须返回 ``status="error"``、``count=0``、
    message 含「陈旧」，且 T 一行不落库 —— 证明 force 只影响「是否抓取」，绝不授权写陈旧数据。
    """
    con = temp_db
    P, T = "2026-09-29", "2026-09-30"
    _seed_trading_days(con, [P, T])
    codes = _codes()
    db.insert_fund_flow_snapshot(_snapshot_df(codes), trade_date=P)

    monkeypatch.setattr(ff, "get_latest_trading_date", lambda: T)
    monkeypatch.setattr(ff, "get_fund_flow_latest_date", lambda: P)
    monkeypatch.setattr(ff, "_fetch_daily_ranking_from_10jqka",
                        lambda: _snapshot_df(codes))

    result = ff.sync_fund_flow_snapshot(force=True)

    assert result["status"] == "error"
    assert result["count"] == 0
    assert "陈旧" in result["message"]
    assert _count(con, T) == 0


def test_cross_module_constants_match():
    """跨模块钉住：读侧哨兵常量必须与写侧守卫常量**逐值一致**（否则两侧会漂移）。"""
    assert fresh.STALE_COMPARE_COLS == db._STALE_COMPARE_COLS
    assert fresh.STALE_IDENTICAL_FRACTION == db.STALE_IDENTICAL_FRACTION
    assert fresh.STALE_MIN_COMPARABLE == db.STALE_MIN_COMPARABLE


if __name__ == "__main__":       # pragma: no cover - 手动自检入口
    import subprocess
    raise SystemExit(subprocess.call([sys.executable, "-m", "pytest", __file__, "-q"]))
