"""
因子「验证器」回归测试（P0-2 / P0-3 / P0-4）。

覆盖：
  (a) backtest_factor_returns 在某有未来数据的日期上 spread 非零；
  (b) 单期输入的 IC_IR 全为 NaN，且 compute_factor_ic_series 在 >=2 个日期时
      IC_IR_* 不是常数；
  (c) vol_20d 随 end_date 变化（同一 symbol 两个日期的值不同）；
  (d) vol_20d 与其口径定义一致：与「用 pandas 直接算最近 20 个交易日收益的
      std × sqrt(252) × 100」在容差内相等（证伪型，独立复算非信 SQL）。

说明
----
本测试不联网。本机 Streamlit 常年开着而 DuckDB 是单写者 → 库可能被应用独占，
此时**精确识别锁异常后 skip**（环境不可用 ≠ 断言失败）；其余异常照常抛出，
绝不 `except Exception: skip`（那会把真正的断言错误一起吞掉）。

⚠️ 早期版本曾把 get_connection 猴补丁成 read_only=True 连接以绕开写锁 —— 那是
DB 被独占窗口期的临时手段，现已删除：它与同进程内其它 rw 连接会撞
`Can't open a connection to same database file with a different configuration`。
"""
import duckdb
import numpy as np
import pytest

import config  # noqa: F401  (供 _skip_if_db_locked 使用)
from data.signals import backtest_factor_returns
from data.ml_factors import (
    compute_all_factors, compute_factor_ic, compute_factor_ic_series,
)

_LOCK_HINTS = ("could not set lock", "conflicting lock", "being used by another process",
               "winerror 32", "另一个程序正在使用此文件")


def _skip_if_db_locked():
    """库被应用独占时跳过。只识别锁异常，其余异常照常抛出。"""
    try:
        con = duckdb.connect(str(config.DB_PATH), read_only=False)
        con.close()
    except (duckdb.IOException, OSError) as exc:
        if any(h in str(exc).lower() for h in _LOCK_HINTS):
            pytest.skip(f"DuckDB 被其它进程独占（应用可能正在运行），跳过：{exc}")
        raise


# ───────────────────────────── (a) P0-2 ─────────────────────────────

def test_backtest_spread_nonzero():
    """backtest_factor_returns 修复后，分组未来收益 spread 必须非零。

    用「按真实前向 5 日收益排序」的合成排名隔离验证 backtest SQL：
    若验证器正确（LEAD 而非 FIRST_VALUE），高分组（真实赢家）收益应显著高于低分组。
    """
    _skip_if_db_locked()
    end = "2026-08-20"
    import data.factors as facmod
    # 取 end 当日有数据且之后有 >=5 个交易日的股票，算真实前向 5 日收益
    conn = facmod.get_connection()
    try:
        df = conn.execute(f"""
            WITH base AS (
                SELECT symbol, trade_date, close,
                    LEAD(close, 5) OVER (PARTITION BY symbol ORDER BY trade_date) AS fwd
                FROM daily_kline WHERE trade_date >= '{end}')
            SELECT symbol, (fwd / close - 1) * 100 AS fret
            FROM base WHERE trade_date = '{end}'
        """).df()
    finally:
        conn.close()
    df = df.dropna(subset=["fret"])
    if df.empty:
        pytest.skip("该日期无足够前向行情数据")

    # 合成排名：composite 越高 = 前向收益越高（赢家在前）
    df = df.sort_values("fret", ascending=False).reset_index(drop=True)
    df["composite"] = df["fret"]

    orig = facmod.compute_composite_ranking
    facmod.compute_composite_ranking = lambda end_date, weights=None: df[["symbol", "composite"]]
    try:
        bt = backtest_factor_returns("composite", end_date=end, periods=[5, 10, 20])
    finally:
        facmod.compute_composite_ranking = orig

    assert not bt.empty, "返回空表（应至少有未来数据）"
    assert "spread" in bt.columns
    # top 与 bottom 不相等，且 spread 非零（允许正负）
    assert (bt["top"] != bt["bottom"]).all(), "top 与 bottom 收益不应相等"
    assert (bt["spread"].abs() > 1e-6).all(), "spread 必须非零（验证器已修复）"
    # 用真实收益排序时，高分组应跑赢低分组 → spread > 0
    assert (bt["spread"] > 0).all(), "按真实收益排序时 spread 应为正"


# ───────────────────────────── (b) P0-3 ─────────────────────────────

def test_single_ic_ir_is_nan_and_series_not_constant():
    """单期 IC_IR 全为 NaN；多期 IC_IR_* 不是常数。"""
    _skip_if_db_locked()
    end = "2026-08-20"
    fac_df = compute_all_factors(end)
    assert not fac_df.empty

    ic = compute_factor_ic(factors_df=fac_df)
    assert "IC_IR" in ic.columns, "compute_factor_ic 应保留 IC_IR 列"
    assert ic["IC_IR"].isna().all(), "单期输入 IC_IR 必须全为 NaN（不再是常数 -0.7）"

    dates = ["2026-05-15", "2026-06-15", "2026-07-15", "2026-08-03",
             "2026-08-20", "2026-09-01", "2026-09-10"]
    series = compute_factor_ic_series(as_of_dates=dates, forward_periods=[5])
    assert not series.empty, "多期 IC 序列不应为空"
    assert "IC_IR_5d" in series.columns
    # 多期 IC_IR 沿时间轴，应是各因子的不同值（非广播常数）
    assert series["IC_IR_5d"].nunique(dropna=True) > 1, "多期 IC_IR_* 不应是常数"
    # 对照 team-lead 参考表：mom_5d 的 IC_5d 应约等于 7 个日期均值 ≈ -0.015
    mom = series[series["Factor"] == "mom_5d"]
    assert not mom.empty
    assert abs(float(mom["IC_5d"].iloc[0]) - (-0.015)) < 0.02, \
        f"mom_5d IC_5d 应≈-0.015，实际 {mom['IC_5d'].iloc[0]}"
    assert int(mom["n_dates"].iloc[0]) == len(dates), "n_dates 应等于实际汇总日期数"


# ───────────────────────────── (c) P0-4 ─────────────────────────────

def test_vol_20d_varies_with_end_date():
    """vol_20d point-in-time：同一 symbol 在不同 end_date 的值必须不同。"""
    _skip_if_db_locked()
    sym = "000001"
    vals = []
    for end in ["2026-05-15", "2026-08-03", "2026-09-10"]:
        f = compute_all_factors(end)
        v = f[f["symbol"] == sym]["vol_20d"]
        assert len(v) == 1, f"{sym} 在 {end} 应有且仅有 1 行 vol_20d"
        vals.append(float(v.iloc[0]))
    assert len(set(round(x, 6) for x in vals)) == 3, \
        f"vol_20d 应随 end_date 变化，实测 {vals}（前视偏差未修复）"


# ───────────────────────────── (d) P0-4 证伪型 ─────────────────────────────

def test_vol_20d_matches_pandas_definition():
    """vol_20d 与「pandas 独立复算最近 20 个交易日收益 std × sqrt(252) × 100」一致。"""
    _skip_if_db_locked()
    end = "2026-08-03"
    f = compute_all_factors(end)
    sub = f[f["vol_20d"].notna()].head(60)
    syms = sub["symbol"].tolist()
    assert syms, "需要至少 1 只有 vol_20d 的股票"

    placeholders = ",".join(["?"] * len(syms))
    import data.ml_factors as mlf
    c = mlf.get_connection()
    try:
        px = c.execute(f"""
            SELECT symbol, trade_date, close FROM daily_kline
            WHERE symbol IN ({placeholders}) AND trade_date <= ?
            ORDER BY symbol, trade_date
        """, syms + [end]).df()
    finally:
        c.close()

    # 独立 pandas 复算每只股票「截至 end 的最近 20 个交易日收益」滚动 std
    expect = {}
    for s, g in px.groupby("symbol"):
        g = g.sort_values("trade_date")
        rets = g["close"].pct_change().tail(20)  # 最近 20 个日收益
        if rets.notna().sum() >= 15:
            expect[s] = rets.std(ddof=1) * np.sqrt(252) * 100

    got = dict(zip(sub["symbol"], sub["vol_20d"]))
    diffs = [abs(got[s] - expect[s]) for s in expect if s in got and expect[s] is not None]
    assert diffs, "没有可对比的股票（vol_20d 与 pandas 复算无交集）"
    max_diff = max(diffs)
    # 容差 0.5：应远小于前视偏差造成的差异（前视口径会使值偏离数个百分点）
    assert max_diff < 0.5, \
        f"vol_20d 与 pandas 独立复算最大偏差 {max_diff:.4f} 超容差（疑似口径错误/前视）"
