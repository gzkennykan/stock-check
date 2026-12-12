"""``analysis.factor_mf_strength`` 的单元测试（纯内存库，不碰生产 DB）。"""
from __future__ import annotations

import duckdb
import pandas as pd
import pytest

from analysis.factor_mf_strength import (
    compute_mf_strength,
    flag_extreme_inflow,
)


def _mk_conn(rows: list[tuple]) -> duckdb.DuckDBPyConnection:
    """rows: (symbol, trade_date, main_net, amount)"""
    con = duckdb.connect(":memory:")
    con.execute(
        "CREATE TABLE daily_kline(symbol VARCHAR, trade_date DATE, "
        "close DOUBLE, amount DOUBLE)"
    )
    con.execute(
        "CREATE TABLE fund_flow_daily_tx(symbol VARCHAR, trade_date DATE, "
        "main_net DOUBLE)"
    )
    for sym, d, net, amt in rows:
        con.execute(
            "INSERT INTO daily_kline VALUES (?, ?, 10.0, ?)", [sym, d, amt]
        )
        con.execute(
            "INSERT INTO fund_flow_daily_tx VALUES (?, ?, ?)", [sym, d, net]
        )
    return con


def test_window_requires_full_history():
    """窗口未满的行必须被剔除，不能拿半窗数据冒充。"""
    rows = [
        ("AAA", "2026-01-05", 100.0, 1000.0),
        ("AAA", "2026-01-06", 100.0, 1000.0),
        ("AAA", "2026-01-07", 100.0, 1000.0),
        ("AAA", "2026-01-08", 100.0, 1000.0),
        ("AAA", "2026-01-09", 100.0, 1000.0),
    ]
    con = _mk_conn(rows)
    try:
        df = compute_mf_strength(con, window=3)
    finally:
        con.close()

    # 5 天数据、窗口 3 ⇒ 只有第 3、4、5 天有值
    assert len(df) == 3
    assert df.trade_date.min() == pd.Timestamp("2026-01-07")
    # 每天净 100、成交额 1000 ⇒ 3 日累计比 = 300/3000 = 0.1
    assert df.mf_strength.tolist() == pytest.approx([0.1] * 3)


def test_strength_is_ratio_not_absolute():
    """比值口径：净额与成交额等比放大时，因子值不变（跨源量级无关）。"""
    base = [("AAA", f"2026-02-0{i}", 50.0, 500.0) for i in range(1, 7)]
    scaled = [("AAA", f"2026-02-0{i}", 5000.0, 50000.0) for i in range(1, 7)]

    out = []
    for rows in (base, scaled):
        con = _mk_conn(rows)
        try:
            out.append(compute_mf_strength(con, window=2).mf_strength.tolist())
        finally:
            con.close()

    assert out[0] == pytest.approx(out[1])
    assert out[0][0] == pytest.approx(0.1)


def test_symbols_are_independent():
    """不同股票的滚动窗口不能互相串。"""
    rows = [
        ("AAA", "2026-03-02", 100.0, 1000.0),
        ("AAA", "2026-03-03", 100.0, 1000.0),
        ("BBB", "2026-03-02", -200.0, 1000.0),
        ("BBB", "2026-03-03", -200.0, 1000.0),
    ]
    con = _mk_conn(rows)
    try:
        df = compute_mf_strength(con, window=2)
    finally:
        con.close()

    got = df.set_index("symbol").mf_strength.to_dict()
    assert got["AAA"] == pytest.approx(0.1)
    assert got["BBB"] == pytest.approx(-0.2)


def test_flag_extreme_uses_per_day_threshold():
    """分位阈值必须逐日独立，不能全样本共用（否则前视）。"""
    df = pd.DataFrame(
        {
            "trade_date": ([pd.Timestamp("2026-04-01")] * 10
                           + [pd.Timestamp("2026-04-02")] * 10),
            "symbol": [f"A{i}" for i in range(10)] + [f"B{i}" for i in range(10)],
            "mf_strength": [i / 100 for i in range(10)] + [100 + i for i in range(10)],
        }
    )
    out = flag_extreme_inflow(df, quantile=0.9)

    d1 = out[out.trade_date == pd.Timestamp("2026-04-01")]
    d2 = out[out.trade_date == pd.Timestamp("2026-04-02")]
    # 每天各 1 只被判极端（90 分位 = 第 10 大）
    assert d1.is_extreme_inflow.sum() == 1
    assert d2.is_extreme_inflow.sum() == 1
    # 且是各自当天最大的那只
    assert d1.loc[d1.is_extreme_inflow, "symbol"].tolist() == ["A9"]
    assert d2.loc[d2.is_extreme_inflow, "symbol"].tolist() == ["B9"]


def test_flag_raises_on_missing_column():
    df = pd.DataFrame({"trade_date": [pd.Timestamp("2026-05-06")], "x": [1.0]})
    with pytest.raises(KeyError):
        flag_extreme_inflow(df)
