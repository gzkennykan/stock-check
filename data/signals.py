"""
量化信号模块：因子有效性回测 + 大盘择时信号 + 市场宽度增强
"""
import pandas as pd
import numpy as np
from .database import get_connection, _table_exists, get_latest_trading_date


def compute_market_breadth_history(end_date: str, lookback_days: int = 500) -> pd.DataFrame:
    """
    计算历史市场宽度指标，用于判断大盘顶底信号。

    指标:
      - 60日均线上方个股占比 (breadth_ma60)
      - 20日均线上方个股占比 (breadth_ma20)
      - 上涨/下跌比 (advance_decline)
      - 腾落线 (ADL - cumulative)
      - 新高/新低比 (NHNL)

    返回:
        DataFrame: trade_date, breadth_ma60, breadth_ma20, adv_ratio, adl, nh_nl, signal
    """
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "daily_kline"):
            return pd.DataFrame()

        base = (pd.to_datetime(end_date) - pd.Timedelta(days=lookback_days * 2)
                ).strftime("%Y-%m-%d")

        df = conn.execute(f"""
            WITH ma AS (
                SELECT symbol, trade_date, close,
                    AVG(close) OVER (PARTITION BY symbol ORDER BY trade_date
                        ROWS 19 PRECEDING) as ma20,
                    AVG(close) OVER (PARTITION BY symbol ORDER BY trade_date
                        ROWS 59 PRECEDING) as ma60,
                    MAX(close) OVER (PARTITION BY symbol ORDER BY trade_date
                        ROWS 59 PRECEDING) as high_60d,
                    MIN(close) OVER (PARTITION BY symbol ORDER BY trade_date
                        ROWS 59 PRECEDING) as low_60d
                FROM daily_kline
                WHERE trade_date >= '{base}'
            ),
            daily AS (
                SELECT trade_date,
                    AVG(CASE WHEN close > ma20 THEN 1.0 ELSE 0.0 END) as breadth_ma20,
                    AVG(CASE WHEN close > ma60 THEN 1.0 ELSE 0.0 END) as breadth_ma60,
                    AVG(CASE WHEN close > ma20 THEN 1.0 ELSE 0.0 END) -
                    AVG(CASE WHEN close < ma20 THEN 1.0 ELSE 0.0 END) as adv_ratio,
                    AVG(CASE WHEN close = high_60d THEN 1.0 ELSE 0.0 END) as nh_pct,
                    AVG(CASE WHEN close = low_60d THEN 1.0 ELSE 0.0 END) as nl_pct
                FROM ma
                WHERE trade_date >= '{base}'
                GROUP BY trade_date
            )
            SELECT * FROM daily ORDER BY trade_date
        """).df()

        conn.close()

        if df.empty:
            return pd.DataFrame()

        df["trade_date"] = pd.to_datetime(df["trade_date"])
        df = df.set_index("trade_date").sort_index()

        # 腾落线（累计）
        df["adl"] = (df["adv_ratio"] * 1000).cumsum()

        # 新高新低比
        df["nh_nl"] = np.where(
            df["nl_pct"] > 0,
            df["nh_pct"] / df["nl_pct"],
            np.where(df["nh_pct"] > 0, 100, 1)
        )

        # 宽度百分比
        df["breadth_ma20"] = (df["breadth_ma20"] * 100).round(1)
        df["breadth_ma60"] = (df["breadth_ma60"] * 100).round(1)
        df["adv_ratio"] = df["adv_ratio"].round(3)

        # ── 市场信号评分 (0-100) ──
        df["signal"] = _compute_market_signal(df)

        return df
    except Exception:
        return pd.DataFrame()
    finally:
        try: conn.close()
        except Exception: pass


def _compute_market_signal(df: pd.DataFrame) -> pd.Series:
    """综合市场信号：越低越接近底部，越高越过热"""
    signal = pd.Series(50.0, index=df.index)

    # 60日宽度偏离
    signal += (df["breadth_ma60"] - 50) * 0.5

    # 涨跌比极端值
    signal += (df["adv_ratio"] * 20).clip(-10, 10)

    # 新高新低比
    if "nh_nl" in df.columns:
        nh_signal = np.where(df["nh_nl"] > 5, 15,
                             np.where(df["nh_nl"] > 2, 5,
                                      np.where(df["nh_nl"] < 0.5, -10, 0)))
        if isinstance(nh_signal, np.ndarray):
            signal = signal + pd.Series(nh_signal, index=signal.index).fillna(0)
        else:
            signal += nh_signal

    return signal.clip(0, 100)


def detect_market_extremes(df: pd.DataFrame) -> pd.DataFrame:
    """
    从市场宽度 DataFrame 检测顶部/底部信号。

    返回:
        DataFrame: date, signal_type (top/bottom), signal_score, indicators
    """
    if df.empty or "signal" not in df.columns:
        return pd.DataFrame()

    events = []

    # 底部信号：信号 < 20 且从下方回升
    bottom = df[df["signal"] < 20].copy()
    if not bottom.empty:
        for idx in bottom.index:
            prev = df.loc[:idx, "signal"].max() if len(df.loc[:idx]) > 1 else 50
            events.append({
                "date": idx.strftime("%Y-%m-%d"),
                "type": "🟢 底部信号",
                "signal": round(bottom.loc[idx, "signal"], 1),
            })

    # 顶部信号：信号 > 80
    top = df[df["signal"] > 80].copy()
    if not top.empty:
        for idx in top.index:
            events.append({
                "date": idx.strftime("%Y-%m-%d"),
                "type": "🔴 顶部信号",
                "signal": round(top.loc[idx, "signal"], 1),
            })

    if not events:
        return pd.DataFrame()

    result = pd.DataFrame(events)
    result = result.sort_values("date", ascending=False).head(30)
    return result.reset_index(drop=True)


def backtest_factor_returns(
    factor_name: str,
    end_date: str = None,
    periods: list[int] = [5, 10, 20],
) -> pd.DataFrame:
    """
    验证因子有效性：将股票按因子分3组，对比各组未来收益。

    分组定义（依赖 compute_composite_ranking 已按 rank 升序排序的 DataFrame）：
      - top    组 = composite 排名最靠前（rank 最小、即综合得分最高）的 n//3 只；
      - bottom 组 = composite 排名最靠后（rank 最大、即综合得分最低）的 n//3 只；
      - mid    组 = 中间的剩余股票（不参与收益对比）。
      其中 n = 全市场股票数，top_n = max(1, n//3)，分组取的是排序后 DataFrame 的
      前 top_n 行（df.iloc[:top_n]）与后 top_n 行（df.iloc[-top_n:]）。

    top/bottom 收益 = 各组内股票「未来 period 个交易日收益」的等权平均（%）。
    未来收益口径：close[D+period] / close[D] - 1（D = end_date，用 LEAD 窗口取
    D 之后第 period 个交易日的收盘价，避免把 end_date 当天算进去）。

    返回:
        DataFrame: period, top, bottom, spread, factor_valid
          - spread       = top 组平均收益 - bottom 组平均收益
          - factor_valid = (spread > 0)，即高分组收益高于低分组

    说明：若 end_date 太接近库内最新交易日、没有足够前向行情（LEAD 为空），
    本函数返回**空 DataFrame**。这是合理行为（样本不足），调用方不应据此
    判定因子无效（空表不含 factor_valid 列）。真实 SQL 异常会直接抛出，不再被吞掉。
    """
    from .database import get_latest_trading_date
    from .factors import compute_composite_ranking

    if end_date is None:
        end_date = get_latest_trading_date()
        if end_date is None:
            return pd.DataFrame()

    # 获取排名（已按 rank 升序排序）
    df = compute_composite_ranking(end_date)
    if df.empty or "composite" not in df.columns:
        return pd.DataFrame()

    # 分三组（依赖排序后顺序：前 top_n = 高分组，后 top_n = 低分组）
    n = len(df)
    top_n = max(1, n // 3)
    df["group"] = "mid"
    df.iloc[:top_n, df.columns.get_loc("group")] = "top"
    df.iloc[-top_n:, df.columns.get_loc("group")] = "bottom"

    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "daily_kline"):
            return pd.DataFrame()

        results = []
        for period in periods:
            # as_of 日期 = end_date（排名日）；前向收益 = close[D+period]/close[D]-1
            for group in ["top", "bottom"]:
                symbols = df[df["group"] == group]["symbol"].tolist()
                if not symbols:
                    continue
                placeholders = ",".join(["?"] * len(symbols))
                # 🔧 修复：用 LEAD(close, period) 取 D 之后第 period 个交易日的收盘价，
                #    不再用 FIRST_VALUE（其首行即当前行 → future_close ≡ close → 收益恒 0）。
                #    去掉 trade_date <= ? 日历日上界（period 是交易日数，应由 LEAD 是否
                #    非空界定前向数据是否充足）。参数顺序：symbols + [start, as_of]。
                r = conn.execute(f"""
                    WITH prices AS (
                        SELECT symbol, trade_date, close,
                            LEAD(close, {int(period)}) OVER (
                                PARTITION BY symbol ORDER BY trade_date
                            ) AS future_close
                        FROM daily_kline
                        WHERE symbol IN ({placeholders}) AND trade_date >= ?
                    )
                    SELECT
                        AVG((future_close / NULLIF(close, 0) - 1) * 100) AS avg_ret
                    FROM prices
                    WHERE trade_date = ?
                      AND future_close IS NOT NULL
                """, symbols + [end_date, end_date]).fetchone()
                if r and r[0] is not None:
                    results.append({
                        "period": f"{period}d",
                        "group": group,
                        "avg_return": round(r[0], 2),
                    })
    finally:
        conn.close()

    if not results:
        return pd.DataFrame()

    result = pd.DataFrame(results)
    pivot = result.pivot(index="period", columns="group", values="avg_return")
    if "top" in pivot.columns and "bottom" in pivot.columns:
        pivot["spread"] = (pivot["top"] - pivot["bottom"]).round(2)
        pivot["factor_valid"] = pivot["spread"] > 0
    return pivot.reset_index()
