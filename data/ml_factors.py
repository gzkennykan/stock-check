"""
ML 因子研究模块：因子检验 + 机器学习排序模型

功能:
  1. 因子 IC/IR 分析 — 信息系数、Rank IC、IC_IR
  2. 因子相关性矩阵 — 冗余检测
  3. LightGBM 排序模型 — 学习非线性因子组合
  4. 分层回测 — 按预测分5组验证单调性
  5. 特征重要性 — 哪些因子真正驱动收益

数据源: DuckDB daily_kline → 计算20+因子 → ML流水线
"""
import numpy as np
import pandas as pd
from datetime import datetime, timedelta

from config import TRADING_DAYS_PER_YEAR
from .database import (
    get_connection, _table_exists, load_ml_factor_cache, save_ml_factor_cache,
    get_latest_trading_date,
)


# ══════════════════════════════════════════════════════════
# 1. 全市场因子计算
# ══════════════════════════════════════════════════════════

_FACTOR_VERSION = 2  # 因子计算逻辑变更时 +1，使旧缓存失效
                 # v2: 修复 vol_20d 前视偏差（P0-4）——加 trade_date<=end_date 上界 +
                 #      行相对窗口，确保是恰好 end_date 之前最近 20 个交易日波动。
                 #      v1 的污染行因 version 不匹配自动失效（不 DELETE）。


def compute_all_factors(end_date: str, force_refresh: bool = False) -> pd.DataFrame:
    """
    在指定日期对全市场计算 20+ 因子（结果落库缓存，同日期二次秒出）。

    缓存按 (trade_date, 版本) 存储于 ml_factor_cache 表：
      - force_refresh=False：命中缓存直接返回，无缓存才重算
      - force_refresh=True ：强制重算并覆盖缓存
    因子计算逻辑变更时递增 _FACTOR_VERSION 自动失效旧缓存。

    返回:
        DataFrame, columns=[symbol, trade_date, close, 因子...]
    """
    if not force_refresh:
        try:
            cached = load_ml_factor_cache(end_date, _FACTOR_VERSION)
        except Exception:
            cached = None
        if cached is not None:
            return cached

    df = _compute_all_factors_sql(end_date)
    if not df.empty:
        try:
            save_ml_factor_cache(df, end_date, _FACTOR_VERSION)
        except Exception:
            pass  # 落库失败不影响本次返回
    return df


def _compute_all_factors_sql(end_date: str) -> pd.DataFrame:
    """
    在指定日期对全市场计算 20+ 因子（纯计算，不做缓存）。

    因子清单:
      动量: mom_5d, mom_10d, mom_20d, mom_60d
      反转: rev_5d (5日涨跌幅反转)
      波动: vol_20d (20日年化波动), vol_60d
      量价: avg_volume_20d, volume_ratio_5d, turnover_20d
      均线偏离: ma20_dev, ma60_dev, ma120_dev
      RSI: rsi_14
      换手: 换手率变化
      收益标准差: std_20d

    返回:
        DataFrame, index=symbol, columns=factor values
    """
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "daily_kline"):
            return pd.DataFrame()

        base = (pd.to_datetime(end_date) - timedelta(days=200)).strftime("%Y-%m-%d")

        df = conn.execute("""
            WITH recent AS (
                SELECT symbol, trade_date, open, high, low, close, volume
                FROM daily_kline
                WHERE trade_date >= ?
            ),
            windowed AS (
                SELECT symbol, trade_date, close, volume,
                    -- 动量
                    LAG(close, 5)  OVER w AS c_5d,
                    LAG(close, 10) OVER w AS c_10d,
                    LAG(close, 20) OVER w AS c_20d,
                    LAG(close, 60) OVER w AS c_60d,
                    -- 价格前1日
                    LAG(close, 1)  OVER w AS c_1d,
                    -- 前20日最高最低
                    MAX(high) OVER (PARTITION BY symbol ORDER BY trade_date ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS high_20d,
                    MIN(low)  OVER (PARTITION BY symbol ORDER BY trade_date ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS low_20d,
                    -- 均量
                    AVG(volume) OVER (PARTITION BY symbol ORDER BY trade_date ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS avg_vol_20d,
                    AVG(volume) OVER (PARTITION BY symbol ORDER BY trade_date ROWS BETWEEN 4 PRECEDING AND CURRENT ROW) AS avg_vol_5d
                FROM recent
                WINDOW w AS (PARTITION BY symbol ORDER BY trade_date)
            ),
            with_ma AS (
                SELECT *,
                    AVG(close) OVER (PARTITION BY symbol ORDER BY trade_date ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS ma20,
                    AVG(close) OVER (PARTITION BY symbol ORDER BY trade_date ROWS BETWEEN 59 PRECEDING AND CURRENT ROW) AS ma60,
                    AVG(close) OVER (PARTITION BY symbol ORDER BY trade_date ROWS BETWEEN 119 PRECEDING AND CURRENT ROW) AS ma120
                FROM windowed
            ),
            with_ret AS (
                SELECT *,
                    (close - c_1d) / NULLIF(c_1d, 0) AS daily_ret
                FROM with_ma
            )
            SELECT symbol, trade_date, close,
                -- 动量因子
                ROUND((close / NULLIF(c_5d, 0) - 1) * 100, 4)  AS mom_5d,
                ROUND((close / NULLIF(c_10d, 0) - 1) * 100, 4) AS mom_10d,
                ROUND((close / NULLIF(c_20d, 0) - 1) * 100, 4) AS mom_20d,
                ROUND((close / NULLIF(c_60d, 0) - 1) * 100, 4) AS mom_60d,
                -- 反转因子(短期反转)
                ROUND((close / NULLIF(c_5d, 0) - 1) * -100, 4) AS rev_5d,
                -- 均线偏离
                ROUND((close - ma20) / NULLIF(ma20, 0) * 100, 4) AS ma20_dev,
                ROUND((close - ma60) / NULLIF(ma60, 0) * 100, 4) AS ma60_dev,
                ROUND((close - ma120) / NULLIF(ma120, 0) * 100, 4) AS ma120_dev,
                -- 量价因子
                ROUND((high_20d - close) / NULLIF(high_20d, 0) * 100, 4) AS dist_20d_high,
                ROUND((close - low_20d) / NULLIF(low_20d, 0) * 100, 4) AS dist_20d_low,
                ROUND(avg_vol_5d / NULLIF(avg_vol_20d, 0), 4) AS vol_ratio_5d,
                LN(NULLIF(avg_vol_20d, 0) + 1) AS log_avg_vol_20d,
                -- 日收益
                daily_ret
            FROM with_ret
            WHERE trade_date = ?
              AND c_20d IS NOT NULL
              AND c_60d IS NOT NULL
              AND ma60 IS NOT NULL
        """, [base, end_date]).df()

        if df.empty:
            return df

        # ── 波动率(滚动std) ──
        # 🔧 P0-4 修复前视偏差：旧实现窗口从 (end_date-100天) 一路延到库内最新日，
        #    导致 vol_20d 实际是「≈150 日波动」且在不同 end_date 重算会得到相同值。
        #    现改为 point-in-time：上界 trade_date <= end_date，并用行相对窗口
        #    ROWS BETWEEN 19 PRECEDING AND CURRENT ROW 取恰好 end_date 之前最近 20 个
        #    交易日收益（20 个日收益 → 21 个收盘价）的滚动 std。样本不足（<15 个非
        #    空日收益）时 vol_20d = NULL，不产生垃圾值。
        base2 = (pd.to_datetime(end_date) - timedelta(days=100)).strftime("%Y-%m-%d")
        # SQRT({TRADING_DAYS_PER_YEAR})：值来自 config 的 int 常量（**非用户输入**），
        # f-string 拼接无注入风险；保留字面量 252 会与 config 漂移。
        vol_df = conn.execute(f"""
            WITH r AS (
                SELECT symbol, trade_date,
                    (close - LAG(close) OVER w)
                        / NULLIF(LAG(close) OVER w, 0) AS ret
                FROM daily_kline
                WHERE trade_date >= ? AND trade_date <= ?
                WINDOW w AS (PARTITION BY symbol ORDER BY trade_date)
            ),
            r2 AS (
                SELECT symbol, trade_date, ret,
                    COUNT(ret) OVER (PARTITION BY symbol ORDER BY trade_date
                        ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS n_ret,
                    STDDEV_SAMP(ret) OVER (PARTITION BY symbol ORDER BY trade_date
                        ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS sd
                FROM r
            )
            SELECT symbol,
                CASE WHEN n_ret >= 15
                     THEN ROUND(sd * SQRT({TRADING_DAYS_PER_YEAR}) * 100, 4)
                     ELSE NULL END AS vol_20d
            FROM r2
            WHERE trade_date = ?
        """, [base2, end_date, end_date]).df()

        df = df.merge(vol_df, on="symbol", how="left")

        # ── RSI(14) ──
        rsi_df = conn.execute("""
            WITH gains AS (
                SELECT symbol, trade_date, close,
                    close - LAG(close,1) OVER (PARTITION BY symbol ORDER BY trade_date) AS delta
                FROM daily_kline WHERE trade_date >= ?
            ),
            smoothed AS (
                SELECT symbol, trade_date,
                    AVG(CASE WHEN delta > 0 THEN delta ELSE 0 END)
                        OVER (PARTITION BY symbol ORDER BY trade_date ROWS BETWEEN 13 PRECEDING AND CURRENT ROW) AS avg_gain,
                    AVG(CASE WHEN delta < 0 THEN -delta ELSE 0 END)
                        OVER (PARTITION BY symbol ORDER BY trade_date ROWS BETWEEN 13 PRECEDING AND CURRENT ROW) AS avg_loss
                FROM gains
            )
            SELECT symbol,
                ROUND(100 - 100 / (1 + avg_gain / NULLIF(avg_loss, 0)), 2) AS rsi_14
            FROM smoothed
            WHERE trade_date = ?
              AND avg_loss > 0
        """, [base2, end_date]).df()
        df = df.merge(rsi_df, on="symbol", how="left")

        return df
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════
# 2. 因子 IC 分析
# ══════════════════════════════════════════════════════════

def compute_factor_ic(
    factors_df: pd.DataFrame,
    forward_periods: list[int] = [1, 5, 20],
    factor_cols: list[str] = None,
) -> pd.DataFrame:
    """
    计算因子 IC（信息系数）= 因子值与未来N日收益的相关系数。

    参数:
        factors_df:      包含 symbol, daily_ret 和各因子列的 DataFrame
        forward_periods: 前向收益周期
        factor_cols:     要评估的因子列（None=自动识别）

    返回:
        DataFrame: columns=factor, IC_1d, IC_5d, IC_20d,
                  RankIC_1d, RankIC_5d, RankIC_20d, IC_IR
    """
    if factors_df.empty or "daily_ret" not in factors_df.columns:
        return pd.DataFrame()

    if factor_cols is None:
        # 🔧 P0-3：排除非因子列。close 只是价格分母、daily_ret 是噪声列，
        #    都不应作为「因子」参与 IC 计算（旧实现漏了 close）。
        exclude = {"symbol", "trade_date", "daily_ret", "close"}
        factor_cols = [c for c in factors_df.columns if c not in exclude]

    # 构建前向收益
    conn = get_connection(read_only=True)
    try:
        fwd_cols = {}
        for p in forward_periods:
            fwd_col = f"fwd_{p}d"
            fwd_cols[p] = fwd_col

        results = []
        for _, row in factors_df.iterrows():
            sym = row["symbol"]
            t_date = row["trade_date"]
            if pd.isna(t_date):
                continue

            r = {"symbol": sym}
            for c in factor_cols:
                r[c] = row.get(c)

            for p, fcol in fwd_cols.items():
                fwd_data = conn.execute("""
                    SELECT close FROM daily_kline
                    WHERE symbol = ? AND trade_date > ?
                    ORDER BY trade_date ASC LIMIT ?
                """, [sym, str(t_date)[:10], p]).fetchall()
                if len(fwd_data) >= p:
                    fwd_close = fwd_data[-1][0]
                    cur_close = row.get("close", row.get("close_val"))
                    r[fcol] = (fwd_close / cur_close - 1) * 100 if cur_close else None
                else:
                    r[fcol] = None
            results.append(r)

        fwd_df = pd.DataFrame(results)
    finally:
        conn.close()

    if fwd_df.empty:
        return pd.DataFrame()

    # 计算 IC
    ic_rows = []
    for factor in factor_cols:
        if factor not in fwd_df.columns:
            continue
        row = {"Factor": factor}
        vals = pd.to_numeric(fwd_df[factor], errors="coerce")

        for p, fcol in fwd_cols.items():
            if fcol not in fwd_df.columns:
                row[f"IC_{p}d"] = None
                row[f"RankIC_{p}d"] = None
                continue
            fwd = pd.to_numeric(fwd_df[fcol], errors="coerce")
            mask = vals.notna() & fwd.notna()
            if mask.sum() < 30:
                row[f"IC_{p}d"] = None
                row[f"RankIC_{p}d"] = None
                continue
            row[f"IC_{p}d"] = round(vals[mask].corr(fwd[mask]), 4)
            row[f"RankIC_{p}d"] = round(
                vals[mask].rank().corr(fwd[mask].rank()), 4)
        ic_rows.append(row)

    ic_df = pd.DataFrame(ic_rows)
    if ic_df.empty:
        return ic_df

    # 用第一个前向周期的 IC 列作为主排序列（用户可能不选 1 日，避免硬编码 IC_1d 导致 KeyError）
    sort_col = f"IC_{forward_periods[0]}d" if forward_periods else None
    if sort_col is None or sort_col not in ic_df.columns:
        ic_cols = [c for c in ic_df.columns if c.startswith("IC_") and c.endswith("d")]
        sort_col = ic_cols[0] if ic_cols else None

    if sort_col is not None:
        # 🔧 P0-3 修复：IC_IR 定义 = mean_t(IC_t)/std_t(IC_t)，须沿时间轴。
        #    本函数输入只是单个 trade_date 的横截面，无法沿时间聚合 → IC_IR 恒为 NaN，
        #    不再输出误导性的广播常数（旧实现对所有因子填同一个 -0.7）。
        #    多期真实 IC_IR 由 compute_factor_ic_series() 提供。
        ic_vals = pd.to_numeric(ic_df[sort_col], errors="coerce")
        ic_df["IC_IR"] = np.nan
        # 按 IC 绝对值降序：用清洗后的数值序列排序，避免 key=abs 作用于含 None 的 object 列报错
        ic_df = ic_df.assign(_abs_sort=ic_vals.abs())
        ic_df = ic_df.sort_values("_abs_sort", ascending=False).drop(columns="_abs_sort")
        return ic_df

    ic_df["IC_IR"] = np.nan
    return ic_df


# ══════════════════════════════════════════════════════════
# 2b. 等间隔 as_of 日期 + 多期 IC 序列（真实验证入口）
# ══════════════════════════════════════════════════════════

def build_as_of_dates(n_periods: int = 6, step: int = 20,
                      end_date: str = None, skip_recent: int = 0) -> list[str]:
    """
    从 end_date（默认库内最新交易日）往前，按 step 个交易日的等间隔取 n_periods 个
    as_of 日期，供 compute_factor_ic_series 做多期 IC 汇总。

    参数:
        n_periods: 取多少个 as_of 日期（如 3/6/12）
        step:      相邻 as_of 日期间隔的交易日数（默认 20）
        end_date:  终点日期，None=最新交易日
        skip_recent: 在步进之前，先丢弃最新的 skip_recent 个交易日。
                     若需要 T+N 前向收益，应传入 skip_recent >= N，否则最新的那些
                     as_of 日期将因缺少后续 N 个交易日的数据而对该期限静默无贡献。

    返回:
        list[str]，按升序排列的 'YYYY-MM-DD'；不足 n_periods 个时返回实际能取到的数量。
    """
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "daily_kline"):
            return []
        ed = end_date or get_latest_trading_date()
        if ed is None:
            return []
        dates = conn.execute(
            "SELECT DISTINCT trade_date FROM daily_kline WHERE trade_date <= ? "
            "ORDER BY trade_date DESC",
            [ed],
        ).df()["trade_date"].tolist()
        if not dates:
            return []
        # dates 降序（最新在前）；先丢弃最新的 skip_recent 个，再按 step 步进取 n_periods 个
        pool = dates[skip_recent:]
        chosen = pool[::step][:n_periods]
        chosen = chosen[::-1]  # 转升序
        return [str(d)[:10] for d in chosen]
    finally:
        conn.close()


def compute_factor_ic_series(
    as_of_dates: list[str],
    forward_periods: list[int] = [1, 5, 20],
    factor_cols: list[str] | None = None,
    version: int | None = None,
) -> pd.DataFrame:
    """
    对每个 as_of 日期算一次横截面 IC，再沿时间轴汇总 —— 因子 IC 的真正验证入口。

    流程：
      1) 每个 as_of 日期调一次 compute_all_factors(date)（复用 ml_factor_cache，不绕过缓存）；
      2) 每条 (date, period) 用「一条 SQL + LEAD 窗口」取该日期之后第 period 个交易日的
         收盘价，前向收益 = close[D+period]/close[D] - 1（起点是 as_of 当日收盘价，非 D+1）；
      3) 逐日期算每个因子的横截面 IC / RankIC（Pearson / 秩相关）；
      4) 沿时间轴对每个 (因子, 期) 取 IC_t 的均值 / std，得到 IC_IR。

    参数:
        as_of_dates:     as_of 日期列表（升序），如 build_as_of_dates 返回
        forward_periods: 前向收益周期，如 [1, 5, 20]
        factor_cols:     因子列（None=自动识别，排除 symbol/trade_date/daily_ret/close 噪声列）
        version:         因子缓存版本（None=用当前 _FACTOR_VERSION）

    返回:
        DataFrame，一个因子一行，列含：
          IC_{p}d / RankIC_{p}d   -- 各期 IC 的**时间序列均值**
          IC_IR_{p}d              -- mean_t(IC_t) / std_t(IC_t)（沿时间轴，不再是常数）
          IC_win_rate_5d          -- IC_t > 0 的占比（仅当 5 在 forward_periods 中计算）
          n_dates                 -- 实际参与汇总的日期数（满足 min_cross_section 的日期）
    """
    if not as_of_dates:
        return pd.DataFrame()

    min_cross_section = 100  # 每个 as_of 日期至少需 100 只股票才计入

    # 1) 各日期因子截面（复用 ml_factor_cache；version 仅用于记录，逻辑版本由 _FACTOR_VERSION 控制）
    factor_dfs: dict[str, pd.DataFrame] = {}
    for d in as_of_dates:
        try:
            fdf = compute_all_factors(d)
        except Exception:
            fdf = pd.DataFrame()
        factor_dfs[d] = fdf

    # 默认因子列（排除非因子噪声列）
    if factor_cols is None:
        sample = next((val for val in factor_dfs.values()
                       if val is not None and not val.empty), None)
        if sample is None:
            return pd.DataFrame()
        exclude = {"symbol", "trade_date", "daily_ret", "close"}
        factor_cols = [c for c in sample.columns if c not in exclude]
    valid_cols = next((val.columns for val in factor_dfs.values()
                       if val is not None and not val.empty), [])
    factor_cols = [c for c in factor_cols if c in valid_cols]

    # 聚合容器：accum[(factor, period)] = {"ic": [...], "ric": [...]}
    accum: dict = {(f, p): {"ic": [], "ric": []}
                   for f in factor_cols for p in forward_periods}
    valid_dates: list = []

    conn = get_connection(read_only=True)
    try:
        for d in as_of_dates:
            fdf = factor_dfs.get(d)
            if fdf is None or fdf.empty or len(fdf) < min_cross_section:
                continue  # 样本不足，跳过该日期（n_dates 如实反映）

            merged = fdf.copy()
            ok_periods = []
            for p in forward_periods:
                r = conn.execute(f"""
                    WITH base AS (
                        SELECT symbol, trade_date, close,
                            LEAD(close, {int(p)}) OVER (
                                PARTITION BY symbol ORDER BY trade_date
                            ) AS fwd_close
                        FROM daily_kline
                        WHERE trade_date >= ?
                    )
                    SELECT symbol, close, fwd_close
                    FROM base
                    WHERE trade_date = ?
                """, [d, d]).df()
                if r.empty:
                    continue
                r["fwd_ret"] = (r["fwd_close"] / r["close"] - 1) * 100
                merged = merged.merge(
                    r[["symbol", "fwd_close", "fwd_ret"]].rename(
                        columns={"fwd_close": f"fwd_close_{p}", "fwd_ret": f"fwd_ret_{p}"}),
                    on="symbol", how="left")
                ok_periods.append(p)

            if not ok_periods:
                continue
            valid_dates.append(d)

            for factor in factor_cols:
                fvals = pd.to_numeric(merged[factor], errors="coerce")
                for p in ok_periods:
                    fwd = pd.to_numeric(merged[f"fwd_ret_{p}"], errors="coerce")
                    mask = fvals.notna() & fwd.notna()
                    if mask.sum() < min_cross_section:
                        continue
                    ic = fvals[mask].corr(fwd[mask])
                    ric = fvals[mask].rank().corr(fwd[mask].rank())
                    accum[(factor, p)]["ic"].append(ic)
                    accum[(factor, p)]["ric"].append(ric)
    finally:
        conn.close()

    if not valid_dates:
        return pd.DataFrame()

    # 2) 沿时间轴汇总
    win_period = 5 if 5 in forward_periods else forward_periods[0]
    rows = []
    for factor in factor_cols:
        row = {"Factor": factor}
        for p in forward_periods:
            ic_list = accum[(factor, p)]["ic"]
            ric_list = accum[(factor, p)]["ric"]
            n = len(ic_list)
            row[f"IC_{p}d"] = round(float(np.mean(ic_list)), 4) if n >= 1 else None
            row[f"RankIC_{p}d"] = round(float(np.mean(ric_list)), 4) if n >= 1 else None
            if n >= 2:
                mean_t = float(np.mean(ic_list))
                std_t = float(np.std(ic_list, ddof=1))
                row[f"IC_IR_{p}d"] = round(mean_t / std_t, 4) if std_t > 0 else None
            else:
                row[f"IC_IR_{p}d"] = None
        # 胜率：IC_t > 0 的占比（仅 win_period 期）
        win_list = accum[(factor, win_period)]["ic"]
        row["IC_win_rate_5d"] = (
            round(float(np.mean([1 if v > 0 else 0 for v in win_list])), 4)
            if win_list else None)
        row["n_dates"] = len(accum[(factor, win_period)]["ic"])
        rows.append(row)

    return pd.DataFrame(rows)


# ══════════════════════════════════════════════════════════
# 3. 因子相关性矩阵
# ══════════════════════════════════════════════════════════

def compute_factor_correlation(
    factors_df: pd.DataFrame,
    factor_cols: list[str] = None,
) -> pd.DataFrame:
    """计算因子间 Pearson 相关系数矩阵"""
    if factors_df.empty:
        return pd.DataFrame()

    if factor_cols is None:
        exclude = {"symbol", "trade_date", "daily_ret", "close"}
        factor_cols = [c for c in factors_df.columns if c not in exclude]

    corr_data = factors_df[factor_cols].apply(pd.to_numeric, errors="coerce")
    return corr_data.corr()


# ══════════════════════════════════════════════════════════
# 4. LightGBM 排序模型
# ══════════════════════════════════════════════════════════

def train_lightgbm_ranker(
    factors_df: pd.DataFrame,
    factor_cols: list[str] = None,
    forward_days: int = 20,
    n_estimators: int = 200,
) -> dict:
    """
    用 LightGBM LambdaRank 学习因子 → 收益排序。

    返回:
        { "model": LGBMRanker, "feature_importance": DataFrame,
          "train_score": float, "factor_cols": list }
    """
    try:
        import lightgbm as lgb
    except ImportError:
        return {"error": "请先安装 lightgbm: pip install lightgbm"}

    if factors_df.empty or "daily_ret" not in factors_df.columns:
        return {"error": "数据不足"}

    if factor_cols is None:
        exclude = {"symbol", "trade_date", "daily_ret", "close"}
        factor_cols = [c for c in factors_df.columns if c not in exclude]

    # 构建未来收益标签
    conn = get_connection(read_only=True)
    try:
        labels = []
        for _, row in factors_df.iterrows():
            sym = row["symbol"]
            t_date = str(row["trade_date"])[:10] if pd.notna(row.get("trade_date")) else None
            if not t_date:
                labels.append(None)
                continue
            fwd = conn.execute(
                "SELECT close FROM daily_kline WHERE symbol=? AND trade_date>? ORDER BY trade_date ASC LIMIT ?",
                [sym, t_date, forward_days]
            ).fetchall()
            if len(fwd) >= forward_days:
                cur = row.get("close") or row.get("close_val") or 0
                labels.append((fwd[-1][0] / cur - 1) * 100 if cur else None)
            else:
                labels.append(None)
    finally:
        conn.close()

    df = factors_df.copy()
    df["label"] = labels
    df = df.dropna(subset=["label"] + factor_cols)
    if len(df) < 100:
        return {"error": f"有效样本仅 {len(df)} 条，需要 >= 100"}

    X = df[factor_cols].astype(float)
    y = df["label"].astype(float)

    # 80/20 切分
    split = int(len(df) * 0.8)
    X_train, X_val = X.iloc[:split], X.iloc[split:]
    y_train, y_val = y.iloc[:split], y.iloc[split:]

    # group: 每个 symbol 计算日均作为 query group（简化）
    # LambdaRank 需要 query groups，这里用单 group 做排序
    train_data = lgb.Dataset(X_train, label=y_train)
    val_data = lgb.Dataset(X_val, label=y_val, reference=train_data)

    params = {
        "objective": "regression",
        "metric": "rmse",
        "boosting_type": "gbdt",
        "num_leaves": 31,
        "learning_rate": 0.05,
        "feature_fraction": 0.8,
        "verbose": -1,
        "n_estimators": n_estimators,
    }

    model = lgb.train(params, train_data, valid_sets=[val_data])

    # 特征重要性
    importance = pd.DataFrame({
        "factor": factor_cols,
        "importance": model.feature_importance(),
    }).sort_values("importance", ascending=False)

    # 验证集 score
    y_pred = model.predict(X_val)
    pred_series = pd.Series(y_pred, index=y_val.index)
    train_score = pred_series.corr(y_val)

    return {
        "model": model,
        "feature_importance": importance,
        "train_score": round(train_score, 4) if not np.isnan(train_score) else 0,
        "factor_cols": factor_cols,
        "n_samples": len(df),
    }


# ══════════════════════════════════════════════════════════
# 5. 分层回测（验证单调性）
# ══════════════════════════════════════════════════════════

def stratified_backtest(
    factors_df: pd.DataFrame,
    scores: pd.Series = None,
    n_groups: int = 5,
    forward_days: int = 20,
    score_col: str = "mom_20d",
) -> pd.DataFrame:
    """
    将股票按因子/预测分分成 N 组，计算每组的未来平均收益。
    验证"分越高 → 收益越高"的单调性。

    返回:
        DataFrame: group(1-5), n_stocks, avg_fwd_return, median_fwd_return,
                   win_rate, cumulative (如果 scores 来自 ML 模型)
    """
    df = factors_df.copy()

    if scores is not None:
        df["_score"] = scores
    elif score_col in df.columns:
        df["_score"] = pd.to_numeric(df[score_col], errors="coerce")
    else:
        return pd.DataFrame({"error": [f"找不到评分列 {score_col}"]})

    df = df.dropna(subset=["_score"])
    if len(df) < n_groups * 10:
        return pd.DataFrame({"error": [f"样本不足 {len(df)}"]})

    df["group"] = pd.qcut(df["_score"], n_groups, labels=list(range(1, n_groups + 1)))

    # 计算每组未来收益
    conn = get_connection(read_only=True)
    results = []
    try:
        for g in range(1, n_groups + 1):
            group_df = df[df["group"] == g]
            fwd_returns = []
            for _, row in group_df.iterrows():
                sym = row["symbol"]
                t_date = str(row.get("trade_date", ""))[:10]
                if not t_date:
                    continue
                fwd = conn.execute(
                    "SELECT close FROM daily_kline WHERE symbol=? AND trade_date>? ORDER BY trade_date ASC LIMIT ?",
                    [sym, t_date, forward_days]
                ).fetchall()
                if len(fwd) >= forward_days:
                    cur = row.get("close") or 0
                    fwd_returns.append((fwd[-1][0] / cur - 1) * 100 if cur else None)

            fwd_series = pd.Series([r for r in fwd_returns if r is not None])
            results.append({
                "group": int(g),
                "n_stocks": len(group_df),
                "avg_fwd_return": round(fwd_series.mean(), 2) if len(fwd_series) > 0 else 0,
                "median_fwd_return": round(fwd_series.median(), 2) if len(fwd_series) > 0 else 0,
                "win_rate": round((fwd_series > 0).mean() * 100, 1) if len(fwd_series) > 0 else 0,
                "std_fwd_return": round(fwd_series.std(), 2) if len(fwd_series) > 0 else 0,
            })
    finally:
        conn.close()

    result_df = pd.DataFrame(results)
    if not result_df.empty:
        # 检查单调性
        top = result_df[result_df["group"] == result_df["group"].max()]["avg_fwd_return"].values
        bottom = result_df[result_df["group"] == result_df["group"].min()]["avg_fwd_return"].values
        if len(top) > 0 and len(bottom) > 0:
            result_df["_monotonic"] = top[0] - bottom[0]  # Top-Bottom spread

    return result_df
