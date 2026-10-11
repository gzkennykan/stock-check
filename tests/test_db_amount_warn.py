"""``data/database.py`` 写入口「缺 amount 告警」守卫（2026-10-10 第二轮）。

背景
----
``insert_kline`` / ``insert_kline_batch`` 在 df 无 amount 列时，兜底写
``write_df["amount"] = None``（历史静默制造了 20,717 行 NULL，数周无人发现）。
现改为按 source 只告警一次（``_SOURCES_REQUIRING_AMOUNT`` 内的 source）。
本文件在 ``tmp_path`` 迷你库上验证：**绝不碰生产库**（monkeypatch ``get_connection``）。

🔴 证伪力映射（把实现改回/改坏，对应断言必变红）
------------------------------------------------
* 删掉 ``insert_kline`` 里的 ``_warn_missing_amount(source)`` 调用
    → ``test_warns_once_for_akshare`` 变红（无告警）；``test_batch_warns_once`` 变红。
* 去掉去重 set（每次调用都告警）→ 两处「恰好 1 次」断言变红。
* 把 ``'yfinance'`` 加进 ``_SOURCES_REQUIRING_AMOUNT``
    → ``test_no_warn_for_yfinance`` 变红。
* df 带 amount 时也告警 → ``test_no_warn_when_amount_present`` 变红。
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
    db_path = tmp_path / "warn.duckdb"
    monkeypatch.setattr(
        dbmod, "get_connection",
        lambda read_only=False: duckdb.connect(str(db_path)))
    # 🔴 模块级可变状态：每个用例前后必须重置，否则用例互相污染
    monkeypatch.setattr(dbmod, "_AMOUNT_MISSING_WARNED", set())
    return db_path


def _df_ohlcv() -> pd.DataFrame:
    """无 amount 的 5 列日线（akshare/tdx/qfq 上游本应带 amount）。"""
    return pd.DataFrame(
        {"open": [1.0], "high": [1.0], "low": [1.0], "close": [1.0], "volume": [100]},
        index=pd.to_datetime(["2026-09-15"]))


def _df_with_amount() -> pd.DataFrame:
    df = _df_ohlcv()
    df["amount"] = [123.0]
    return df


def _warn_lines(out: str) -> list[str]:
    return [ln for ln in out.splitlines() if "amount" in ln and "NULL" in ln]


def test_warns_once_for_akshare(mini, capsys):
    """akshare 缺 amount：连调两次，告警**恰好一次**（按 source 去重）。"""
    dbmod.insert_kline("600000", _df_ohlcv(), source="akshare")
    dbmod.insert_kline("600001", _df_ohlcv(), source="akshare")

    warns = _warn_lines(capsys.readouterr().out)
    assert len(warns) == 1, f"缺 amount 应只告警一次，实际 {len(warns)} 条"


def test_batch_warns_once(mini, capsys):
    """insert_kline_batch 缺 amount：也恰好告警一次。"""
    recs = [{"symbol": "600000", "df": _df_ohlcv(), "source": "akshare"},
            {"symbol": "600001", "df": _df_ohlcv(), "source": "akshare"}]
    dbmod.insert_kline_batch(recs)
    dbmod.insert_kline_batch(recs)

    warns = _warn_lines(capsys.readouterr().out)
    assert len(warns) == 1, f"batch 缺 amount 应只告警一次，实际 {len(warns)} 条"


def test_no_warn_for_yfinance(mini, capsys):
    """source 不在 ``_SOURCES_REQUIRING_AMOUNT``（yfinance 本就无成交额）→ 不告警。"""
    dbmod.insert_kline("AAPL", _df_ohlcv(), source="yfinance")

    out = capsys.readouterr().out
    assert "缺少 amount" not in out, f"yfinance 不应告警：{out!r}"


def test_no_warn_when_amount_present(mini, capsys):
    """df 带 amount → 不告警，且 amount 正确落库。"""
    n = dbmod.insert_kline("600001", _df_with_amount(), source="akshare")

    out = capsys.readouterr().out
    assert "缺少 amount" not in out, f"带 amount 不应告警：{out!r}"
    assert n == 1
    con = duckdb.connect(str(mini), read_only=True)
    try:
        assert con.execute(
            "SELECT amount FROM daily_kline WHERE symbol = '600001'").fetchone()[0] == 123.0
    finally:
        con.close()
