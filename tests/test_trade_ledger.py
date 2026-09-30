# -*- coding: utf-8 -*-
"""持仓台账守卫（trade_ledger）—— P0 回归护栏。

背景
----
旧实现把持仓写进 ``data_cache/portfolio_state.json``，并用 ``buy_date="NEXT_OPEN"``
标记「次日开盘成交」：该文件不存在时卖出循环一次都不进（卖单恒为 5 字节表头），且次日
``pd.Timestamp("NEXT_OPEN")`` 必抛 ``DateParseError``；计划价被当成成交价。

本工单把持仓落到 DuckDB 的 ``trade_ledger`` 台账表，做成**两阶段「挂单 → 结算」**：
``--commit`` 只写 ``status='PENDING'`` 挂单，下一次运行用真实开盘价结算为 ``FILLED``。

验收口径
--------
按本项目规矩「**回退这个改动，哪个测试会红？**」—— 每条守卫都必须能证伪自己。

设计要点
--------
* 不联网、不碰生产库：每例用 ``tmp_path`` 造临时 duckdb，monkeypatch
  ``data.database.get_connection`` 指向临时库（每次返回新连接，语义与生产
  ``_SharedConnection`` 的 no-op ``close()`` 等价）。
* ``_settle_rows`` / ``_fifo_match`` 是纯函数，直接喂构造输入即可单测。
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

import data.database as dbmod  # noqa: E402


# ────────────────────────── 夹具：临时 duckdb ──────────────────────────

@pytest.fixture
def ledger(tmp_path, monkeypatch):
    """建临时库并把 ``get_connection`` 指过去（每次返回新连接）。"""
    db = tmp_path / "ledger.duckdb"
    con0 = duckdb.connect(str(db))
    try:
        dbmod._ensure_tables(con0)
    finally:
        con0.close()

    def _get(read_only: bool = False):
        return duckdb.connect(str(db))

    monkeypatch.setattr(dbmod, "get_connection", _get)
    return db


def _row(ledger_id, symbol, side, status, plan_date, shares, *,
         name=None, trade_date=None, price=None, plan_price=None, fee=0.0,
         amount=None, reason=None):
    return dict(ledger_id=ledger_id, symbol=symbol, name=name, side=side,
                status=status, plan_date=plan_date, trade_date=trade_date,
                plan_price=plan_price, price=price, shares=shares, fee=fee,
                amount=amount, reason=reason)


# ────────────────────────── 1. 建表 + 无二级索引 ──────────────────────────

def test_ensure_tables_creates_trade_ledger_without_secondary_index(ledger):
    """``_ensure_tables`` 建出 trade_ledger，且该表**没有任何二级索引**。"""
    con = duckdb.connect(str(ledger))
    try:
        tables = [r[0] for r in con.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema='main'").fetchall()]
        # 判别性：库确实建好了（否则「表都没建」也会让下面的断言假绿）
        assert "daily_kline" in tables, tables
        assert "trade_ledger" in tables, tables

        tl_idx = [r[0] for r in con.execute(
            "SELECT index_name FROM duckdb_indexes() "
            "WHERE table_name = 'trade_ledger'").fetchall()]
    finally:
        con.close()
    assert tl_idx == [], f"trade_ledger 不应有二级索引（DuckDB 靠 zone-map），却有 {tl_idx}"


def test_trade_ledger_index_guard_is_load_bearing(ledger):
    """证伪力：真在 trade_ledger 上 CREATE INDEX → 同一检测路径必须报红。"""
    con = duckdb.connect(str(ledger))
    try:
        con.execute("CREATE INDEX idx_tl_probe ON trade_ledger(symbol)")
        tl_idx = [r[0] for r in con.execute(
            "SELECT index_name FROM duckdb_indexes() "
            "WHERE table_name = 'trade_ledger'").fetchall()]
    finally:
        con.close()
    assert tl_idx == ["idx_tl_probe"], "把二级索引造回来后守卫必须报红（否则是橡皮图章）"


# ────────────────────────── 2/3. FIFO 重建 + 已实现盈亏 ──────────────────────────

def _three_fills():
    return pd.DataFrame([
        _row("BUY-2026-09-28-600036-0", "600036", "BUY", "FILLED", "2026-09-28",
             100, name="招商银行", trade_date="2026-09-28", price=40.00,
             plan_price=40.0, fee=5.0, amount=4000.0),
        _row("BUY-2026-09-28-000001-0", "000001", "BUY", "FILLED", "2026-09-28",
             200, name="平安银行", trade_date="2026-09-28", price=11.00,
             plan_price=11.0, fee=5.0, amount=2200.0),
        _row("SELL-2026-09-30-600036-0", "600036", "SELL", "FILLED", "2026-09-30",
             100, name="招商银行", trade_date="2026-09-30", price=44.00,
             plan_price=44.0, fee=6.0, amount=4400.0),
    ])


def test_reconstruct_positions_fifo_closes_600036(ledger):
    """喂 3 笔 FILLED → 恰 1 行未平仓：000001/200/11.00，且 600036 已平仓。"""
    dbmod.insert_trade_ledger(_three_fills(), mode="paper")
    pos = dbmod.reconstruct_positions(mode="paper")

    assert len(pos) == 1, pos.to_string(index=False)
    row = pos.iloc[0]
    assert str(row["symbol"]) == "000001"
    assert int(row["shares"]) == 200
    assert abs(float(row["buy_price"]) - 11.00) < 1e-9
    assert "600036" not in set(pos["symbol"].astype(str)), "600036 已平仓，不应在未平仓里"


def test_realized_pnl_600036_hand_computed(ledger):
    """已实现盈亏手算：600036 == (44-40)*100 - 5 - 6 = 389.00。"""
    dbmod.insert_trade_ledger(_three_fills(), mode="paper")
    rp = dbmod.realized_pnl(mode="paper")
    got = float(rp.set_index("symbol").loc["600036", "realized_pnl"])
    assert abs(got - 389.00) < 1e-6, f"期望 389.00，实得 {got}"


# ────────────────────────── 4. 幂等 ──────────────────────────

def test_reimport_is_idempotent(ledger):
    """同一 df 导入两次 → get_trade_ledger() 行数不变（按 ledger_id upsert）。"""
    df = _three_fills()
    dbmod.insert_trade_ledger(df, mode="paper")
    n1 = len(dbmod.get_trade_ledger())
    dbmod.insert_trade_ledger(df, mode="paper")
    n2 = len(dbmod.get_trade_ledger())
    assert n1 == n2 == 3, (n1, n2)


# ────────────────────────── 5. 校验响亮 ──────────────────────────

@pytest.mark.parametrize("label,bad", [
    ("非法 side",
     pd.DataFrame([_row("X1", "600036", "HOLD", "PENDING", "2026-09-28", 100)])),
    ("shares=0",
     pd.DataFrame([_row("X2", "600036", "BUY", "PENDING", "2026-09-28", 0)])),
    ("PENDING 却给了 trade_date",
     pd.DataFrame([_row("X3", "600036", "BUY", "PENDING", "2026-09-28", 100,
                        trade_date="2026-09-28")])),
    ("ledger_id 重复",
     pd.DataFrame([_row("X4", "600036", "BUY", "PENDING", "2026-09-28", 100),
                   _row("X4", "000001", "BUY", "PENDING", "2026-09-28", 100)])),
    ("FILLED 缺 price",
     pd.DataFrame([_row("X5", "600036", "BUY", "FILLED", "2026-09-28", 100,
                        trade_date="2026-09-28", price=None)])),
])
def test_validation_raises_loudly(ledger, label, bad):
    """各类非法输入必须各自 raise（严禁静默吞掉）。"""
    with pytest.raises(ValueError):
        dbmod.insert_trade_ledger(bad, mode="paper")


def test_valid_rows_do_not_raise(ledger):
    """判别性：合法输入**不** raise（否则上面的用例可能因「任何输入都炸」而假绿）。"""
    ok = pd.DataFrame([
        _row("OK-P", "600036", "BUY", "PENDING", "2026-09-28", 100, plan_price=40.0),
        _row("OK-F", "600036", "BUY", "FILLED", "2026-09-28", 100,
             trade_date="2026-09-28", price=40.0, fee=5.0, amount=4000.0),
    ])
    n = dbmod.insert_trade_ledger(ok, mode="paper")
    assert n == 2


# ────────────────────────── 6. 结算判别用例（纯函数） ──────────────────────────

def test_settle_rows_uses_real_open_and_keeps_unfilled_pending():
    """判别用例：有成交日的结算出真实开盘价；窗口内无交易日 → 仍 PENDING 不瞎填。"""
    pending = pd.DataFrame([
        _row("BUY-2026-09-28-600036-0", "600036", "BUY", "PENDING", "2026-09-28",
             100, name="招商银行", plan_price=40.0),
        _row("BUY-2026-09-28-000002-0", "000002", "BUY", "PENDING", "2026-09-28",
             100, name="万科A", plan_price=10.0),
    ])
    kline = pd.DataFrame([
        dict(symbol="600036", trade_date="2026-09-29", open=40.5),
        # 000002：窗口内没有任何交易日
    ])

    out = dbmod._settle_rows(pending, kline, "2026-09-30")
    idx = out.set_index("ledger_id")

    filled = idx.loc["BUY-2026-09-28-600036-0"]
    assert str(filled["status"]) == "FILLED"
    assert abs(float(filled["price"]) - 40.5) < 1e-9
    assert str(pd.Timestamp(filled["trade_date"]).date()) == "2026-09-29"
    # fee = buy_cost(40.5*100) = max(4050*0.0003,5) + 4050*0.00001 = 5.0405
    assert abs(float(filled["fee"]) - 5.0405) < 1e-9
    assert abs(float(filled["amount"]) - 4050.0) < 1e-9

    still = idx.loc["BUY-2026-09-28-000002-0"]
    assert str(still["status"]) == "PENDING", "窗口内无交易日时必须仍为 PENDING"
    assert pd.isna(still["price"])
    assert pd.isna(still["trade_date"])


def test_settle_rows_respects_as_of_upper_bound():
    """判别性：窗口上界 ``as_of`` 之外的成交日不得被采用（否则窗界形同虚设）。"""
    pending = pd.DataFrame([
        _row("BUY-2026-09-28-600036-0", "600036", "BUY", "PENDING", "2026-09-28",
             100, plan_price=40.0),
    ])
    kline = pd.DataFrame([
        dict(symbol="600036", trade_date="2026-10-08", open=41.0),  # 晚于 as_of
    ])
    out = dbmod._settle_rows(pending, kline, "2026-09-30")
    assert str(out.iloc[0]["status"]) == "PENDING", "as_of 之外的成交日不应被采用"


def test_settle_pending_orders_roundtrip(ledger):
    """端到端：PENDING 写入 → settle_pending_orders 用真实开盘价结算 → FILLED。"""
    dbmod.insert_trade_ledger(pd.DataFrame([
        _row("BUY-2026-09-28-600036-0", "600036", "BUY", "PENDING", "2026-09-28",
             100, name="招商银行", plan_price=40.0),
        _row("BUY-2026-09-28-000002-0", "000002", "BUY", "PENDING", "2026-09-28",
             100, name="万科A", plan_price=10.0),
    ]), mode="paper")
    con = duckdb.connect(str(ledger))
    try:
        con.execute(
            "INSERT INTO daily_kline (symbol, trade_date, open, high, low, close, volume) "
            "VALUES ('600036', DATE '2026-09-29', 40.5, 40.5, 40.5, 40.5, 1.0)")
    finally:
        con.close()

    rep = dbmod.settle_pending_orders(as_of="2026-09-30", mode="paper")
    counts = rep["result"].value_counts().to_dict()
    assert counts.get("settled") == 1 and counts.get("still_pending") == 1, counts

    led = dbmod.get_trade_ledger().set_index("ledger_id")
    assert str(led.loc["BUY-2026-09-28-600036-0", "status"]) == "FILLED"
    assert abs(float(led.loc["BUY-2026-09-28-600036-0", "price"]) - 40.5) < 1e-9
    assert str(led.loc["BUY-2026-09-28-000002-0", "status"]) == "PENDING"


# ────────────────────────── 7. delete 必须带筛选 ──────────────────────────

def test_delete_without_filter_raises(ledger):
    """``delete_trade_ledger()`` 不给任何筛选条件 → raise（防清空整表）。"""
    dbmod.insert_trade_ledger(_three_fills(), mode="paper")
    with pytest.raises(ValueError):
        dbmod.delete_trade_ledger()
    # 判别性：确实没删
    assert len(dbmod.get_trade_ledger()) == 3


def test_delete_with_mode_filter_works(ledger):
    """带筛选条件时正常删除，返回删除行数。"""
    dbmod.insert_trade_ledger(_three_fills(), mode="paper")
    n = dbmod.delete_trade_ledger(mode="paper")
    assert n == 3
    assert len(dbmod.get_trade_ledger()) == 0


# ────────────────────────── 8. 卖超 → 响亮失败 ──────────────────────────

def test_oversell_raises(ledger):
    """卖出量超过该 symbol 累计持仓 → raise（不许静默出现负仓）。"""
    dbmod.insert_trade_ledger(pd.DataFrame([
        _row("BUY-2026-09-28-000001-0", "000001", "BUY", "FILLED", "2026-09-28",
             200, name="平安银行", trade_date="2026-09-28", price=11.0,
             plan_price=11.0, fee=5.0, amount=2200.0),
        _row("SELL-2026-09-30-000001-0", "000001", "SELL", "FILLED", "2026-09-30",
             500, name="平安银行", trade_date="2026-09-30", price=12.0,
             plan_price=12.0, fee=6.0, amount=6000.0),
    ]), mode="paper")
    with pytest.raises(ValueError):
        dbmod.reconstruct_positions(mode="paper")
    with pytest.raises(ValueError):
        dbmod.realized_pnl(mode="paper")


# ────────────────────────── 9. 现金余额 ──────────────────────────

def test_compute_cash_balance(ledger):
    """现金 = 初始 - Σ(BUY amount+fee) + Σ(SELL amount-fee)。"""
    dbmod.insert_trade_ledger(_three_fills(), mode="paper")
    cash = dbmod.compute_cash_balance(1_000_000.0, mode="paper")
    expected = 1_000_000.0 - (4000.0 + 5.0) - (2200.0 + 5.0) + (4400.0 - 6.0)
    assert abs(cash - expected) < 1e-9, (cash, expected)


if __name__ == "__main__":       # pragma: no cover - 手动自检入口
    raise SystemExit(pytest.main([__file__, "-q"]))
