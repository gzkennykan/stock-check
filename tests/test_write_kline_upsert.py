"""``data/database.py::_write_kline_df`` 的 amount NULL-覆盖修复守卫（2026-10）。

背景
----
原 ``_write_kline_df`` 用 ``INSERT OR REPLACE INTO daily_kline BY NAME SELECT * FROM w``
**整行替换**：同 ``(symbol, trade_date)`` 重写时，若上游 df 缺 amount（兜底写 None），
会把**已有真实 amount 覆盖回 NULL**（历史静默制造 20,717 行 NULL；告警只提示、不阻止）。
现改为 ``ON CONFLICT (symbol, trade_date) DO UPDATE``，并对 amount 施加
``amount = COALESCE(excluded.amount, daily_kline.amount)``——NULL 永不覆盖非 NULL，
其余列仍由新数据覆盖；而库内为 NULL 时又能被新的非空值填上。

本文件在 ``tmp_path`` 迷你库上验证：**绝不碰生产库**（monkeypatch ``get_connection``）。

🔴 证伪力映射（把实现改回/改坏，对应断言必变红）
------------------------------------------------
* 把 ``_build_kline_upsert_sql`` 的 amount 分支
  ``amount = COALESCE(excluded.amount, daily_kline.amount)`` 改回 ``amount = excluded.amount``
  （等价旧 ``INSERT OR REPLACE`` 整行替换）
    → ``test_amount_preserved_when_incoming_null`` 变红（已有非 NULL amount 被 None 覆盖）；
    → ``test_build_sql_coalesce_only_for_amount`` 变红（SQL 文本里没有 COALESCE）。
* 把 UPSERT 整体改回 ``INSERT OR REPLACE``（去掉 ``ON CONFLICT ... DO UPDATE``）
    → 同上两用例变红。
* 去掉 ``ON CONFLICT (symbol, trade_date) DO UPDATE`` 子句
    → 主键冲突时直接抛错，用例 1/2 变红。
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


@pytest.fixture
def mini(tmp_path, monkeypatch):
    """迷你库 + 把 get_connection 指向它（每次调用新连接），并复位告警去重状态。"""
    db_path = tmp_path / "upsert.duckdb"
    monkeypatch.setattr(
        dbmod, "get_connection",
        lambda read_only=False: duckdb.connect(str(db_path)))
    # 🔴 模块级可变状态：每个用例前后必须重置，否则用例互相污染
    monkeypatch.setattr(dbmod, "_AMOUNT_MISSING_WARNED", set())
    return db_path


def _df(close: float = 1.0, *, amount: float | None = None, date: str = "2026-09-15") -> pd.DataFrame:
    """构造单行日线；``amount`` 为 None 时**不带 amount 列**（上游缺列场景）。"""
    data = {"open": [1.0], "high": [1.0], "low": [1.0], "close": [close], "volume": [100]}
    if amount is not None:
        data["amount"] = [amount]
    return pd.DataFrame(data, index=pd.to_datetime([date]))


def _fetch(db_path, sql: str):
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def test_amount_preserved_when_incoming_null(mini):
    """已有非 NULL amount：用缺 amount 的 df 覆盖写，amount **必须保留**，其余列被覆盖。"""
    dbmod.insert_kline("600000", _df(close=10.0, amount=10500.0), source="tdx")
    # 无 amount → insert_kline 兜底写 None；旧 INSERT OR REPLACE 会把 10500.0 覆盖成 NULL
    dbmod.insert_kline("600000", _df(close=11.0), source="akshare")

    rows = _fetch(mini, "SELECT amount, close, source FROM daily_kline "
                        "WHERE symbol = '600000' AND trade_date = DATE '2026-09-15'")
    assert len(rows) == 1
    amount, close, source = rows[0]
    assert amount == 10500.0, f"已有非 NULL amount 被覆盖了：{amount!r}"
    assert close == 11.0, f"其余列应被新值覆盖，close={close!r}"
    assert source == "akshare", f"source 应被新值覆盖：{source!r}"


def test_amount_filled_when_db_null(mini):
    """库内 amount 为 NULL：带 amount 的写入应把它填上。"""
    dbmod.insert_kline("600000", _df(close=10.0), source="akshare")   # 库内 amount = NULL
    dbmod.insert_kline("600000", _df(close=10.0, amount=999.0), source="tdx")

    amount = _fetch(mini, "SELECT amount FROM daily_kline "
                          "WHERE symbol = '600000' AND trade_date = DATE '2026-09-15'")[0][0]
    assert amount == 999.0, f"库内 NULL 应被非空值填上：{amount!r}"


def test_new_row_inserted(mini):
    """不同 trade_date 不冲突 → 正常插入，行数 +1。"""
    dbmod.insert_kline("600000", _df(close=10.0, amount=1.0, date="2026-09-15"), source="tdx")
    dbmod.insert_kline("600000", _df(close=12.0, amount=2.0, date="2026-09-16"), source="tdx")

    n = _fetch(mini, "SELECT count(*) FROM daily_kline WHERE symbol = '600000'")[0][0]
    assert n == 2, f"不冲突的新 (symbol, trade_date) 应正常插入，实际 {n} 行"


def test_build_sql_coalesce_only_for_amount():
    """SQL 构造：UPSERT 冲突键正确，且 **只有 amount 用 COALESCE**，其余列均 excluded.<col>。"""
    cols = ["open", "high", "low", "close", "volume", "amount",
            "symbol", "source", "trade_date", "updated_at"]
    sql = dbmod._build_kline_upsert_sql(cols)

    assert "ON CONFLICT (symbol, trade_date) DO UPDATE" in sql
    assert "amount = COALESCE(excluded.amount, daily_kline.amount)" in sql
    # 仅 amount 使用 COALESCE，其余列一律 excluded.<col>
    assert sql.count("COALESCE") == 1, f"COALESCE 只应出现在 amount 列：{sql}"
    assert "close = excluded.close" in sql
    assert "updated_at = excluded.updated_at" in sql
    # 冲突键不得出现在 SET 子句里
    assert "symbol = excluded.symbol" not in sql
    assert "trade_date = excluded.trade_date" not in sql
