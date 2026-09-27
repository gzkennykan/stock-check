"""
多因子选股评分模块 — 基于 DuckDB 的 SQL 窗口函数，在全市场股票上计算因子得分
此外包含实时快照维度的上涨值博率评分 _compute_upside_score
"""
import numpy as np
import pandas as pd
from config import TRADING_DAYS_PER_YEAR
from .database import get_connection, _table_exists, _cached
from .neutralize import neutralize_score, neutralize_series

# 因子结果缓存 TTL（秒）：各因子只依赖 end_date，结果按日缓存避免每次交互全表重扫。
_FACTOR_TTL = 1800

# 综合分「子分」注册表：key = compute_composite_ranking 的 weights 键，value = 输出列名
COMPOSITE_SUBSCORES = {
    "momentum":   "mom_score",
    "volatility": "vol_score",
    "volume":     "vol_score_raw",
    "trend":      "trend_score",
    "drawdown":   "dd_score",
}
# 当前手拍的默认权重（唯一真相源）
COMPOSITE_DEFAULT_WEIGHTS = {
    "momentum": 0.30, "volatility": 0.15, "volume": 0.20,
    "trend": 0.20, "drawdown": 0.15,
}
# 显著性的 t 统计量阈值（|t| >= MIN_SIGNIF_T 才算统计显著）；不要硬编码 2，统一引用本常量。
MIN_SIGNIF_T = 2.0


def _cached_factor(name: str, end_date: str, fn):
    """按日期缓存单个因子结果（5 个因子只依赖 end_date，权重影响的是下游线性合并）。"""
    return _cached(f"factor_{name}_{end_date}", _FACTOR_TTL, fn)


def compute_momentum(end_date: str) -> pd.DataFrame:
    """
    计算全市场动量因子（5日/10日/20日/60日收益率）。

    返回:
        DataFrame: symbol, mom_5d, mom_10d, mom_20d, mom_60d
    """
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "daily_kline"):
            return pd.DataFrame()

        # 取 100 个日历日之前的数据，确保覆盖 60 个交易日
        base_date = (
            pd.to_datetime(end_date) - pd.Timedelta(days=100)
        ).strftime("%Y-%m-%d")

        df = conn.execute("""
            WITH priced AS (
                SELECT symbol, trade_date, close,
                    LAG(close, 5)  OVER (PARTITION BY symbol ORDER BY trade_date) as c_5d,
                    LAG(close, 10) OVER (PARTITION BY symbol ORDER BY trade_date) as c_10d,
                    LAG(close, 20) OVER (PARTITION BY symbol ORDER BY trade_date) as c_20d,
                    LAG(close, 60) OVER (PARTITION BY symbol ORDER BY trade_date) as c_60d
                FROM daily_kline
                WHERE trade_date >= ?
            )
            SELECT symbol,
                ROUND((close / NULLIF(c_5d, 0) - 1) * 100, 2) as mom_5d,
                ROUND((close / NULLIF(c_10d, 0) - 1) * 100, 2) as mom_10d,
                ROUND((close / NULLIF(c_20d, 0) - 1) * 100, 2) as mom_20d,
                ROUND((close / NULLIF(c_60d, 0) - 1) * 100, 2) as mom_60d
            FROM priced
            WHERE trade_date = ?
              AND c_5d IS NOT NULL
              AND c_20d IS NOT NULL
        """, [base_date, end_date]).df()

        return df
    finally:
        conn.close()


def compute_volatility(end_date: str, window: int = 20) -> pd.DataFrame:
    """
    计算全市场波动率因子（滚动 std × 年化 √TRADING_DAYS_PER_YEAR；该常量来自 config）。

    返回:
        DataFrame: symbol, vol_20d (年化波动率 %), vol_rank_score (0-100)
    """
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "daily_kline"):
            return pd.DataFrame()

        base = pd.to_datetime(end_date) - pd.Timedelta(days=60)
        base = base.strftime("%Y-%m-%d")

        # SQRT({TRADING_DAYS_PER_YEAR})：值来自 config 的 int 常量（**非用户输入**），
        # f-string 拼接无注入风险；保留字面量 252 会与 config 漂移。
        df = conn.execute(f"""
            WITH rets AS (
                SELECT symbol, trade_date,
                    (close - LAG(close, 1) OVER (PARTITION BY symbol ORDER BY trade_date))
                    / NULLIF(LAG(close, 1) OVER (PARTITION BY symbol ORDER BY trade_date), 0) as daily_ret
                FROM daily_kline
                WHERE trade_date >= ?
            )
            SELECT symbol, ROUND(STDDEV_SAMP(daily_ret) * SQRT({TRADING_DAYS_PER_YEAR}) * 100, 2) as vol_20d
            FROM rets
            WHERE trade_date <= ?
            GROUP BY symbol
            HAVING COUNT(*) >= 15
        """, [base, end_date]).df()

        if not df.empty:
            df["vol_rank_score"] = (
                (1 - df["vol_20d"].rank(pct=True)) * 100
            ).round(1)
        return df
    finally:
        conn.close()


def compute_volume_score(end_date: str) -> pd.DataFrame:
    """
    计算成交量/流动性因子（最近 5 日平均相对 20 日平均的比值）。

    返回:
        DataFrame: symbol, vol5_ratio (0-200 range), volume_rank_score
    """
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "daily_kline"):
            return pd.DataFrame()

        base = (pd.to_datetime(end_date) - pd.Timedelta(days=60)
                ).strftime("%Y-%m-%d")
        vol5_start = (pd.to_datetime(end_date) - pd.Timedelta(days=7)
                      ).strftime("%Y-%m-%d")

        df = conn.execute("""
            WITH vol_avg AS (
                SELECT symbol, trade_date, volume,
                    AVG(volume) OVER (PARTITION BY symbol ORDER BY trade_date
                        ROWS 19 PRECEDING) as avg_vol_20d
                FROM daily_kline
                WHERE trade_date >= ?
            ),
            rel_vol AS (
                SELECT symbol, trade_date, volume, avg_vol_20d,
                    volume / NULLIF(avg_vol_20d, 0) as rel_vol
                FROM vol_avg
                WHERE trade_date <= ?
                  AND avg_vol_20d > 0
            )
            SELECT symbol,
                ROUND(AVG(rel_vol), 2) as vol5_ratio
            FROM rel_vol
            WHERE trade_date >= ?
            GROUP BY symbol
            HAVING COUNT(*) >= 3
        """, [base, end_date, vol5_start]).df()

        if not df.empty:
            # 活跃度得分: 成交量适中最优 (0.5-2.0 区间给高分)
            df["volume_rank_score"] = df["vol5_ratio"].apply(
                lambda x: max(0, min(100, 100 - abs(1.5 - x) * 60))
            ).round(1)
        return df
    finally:
        conn.close()


def compute_trend_factor(end_date: str) -> pd.DataFrame:
    """
    历史 K 线趋势因子（收盘价距 MA20/MA60 的偏离度），compute_composite_ranking 的输入组件。

    ⚠️ 与面向用户的「实时快照顺势分」compute_trend_score(df) 是两个不同函数、不同语义：
    本函数基于 daily_kline 历史 K 线、接收 end_date 字符串；compute_trend_score 接收实时快照
    DataFrame、返回 0-100 的「顺势分」。二者返回列都叫 trend_score，但来源与口径不同。
    返回列名 trend_score 保持不变（下游 UI 依赖）。

    返回:
        DataFrame: symbol, ma20_dist (%), ma60_dist (%), trend_score
    """
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "daily_kline"):
            return pd.DataFrame()

        base = (pd.to_datetime(end_date) - pd.Timedelta(days=120)
                ).strftime("%Y-%m-%d")

        df = conn.execute("""
            WITH ma_data AS (
                SELECT symbol, trade_date, close,
                    AVG(close) OVER w20 as ma20,
                    AVG(close) OVER w60 as ma60
                FROM daily_kline
                WHERE trade_date >= ?
                WINDOW
                    w20 AS (PARTITION BY symbol ORDER BY trade_date ROWS 19 PRECEDING),
                    w60 AS (PARTITION BY symbol ORDER BY trade_date ROWS 59 PRECEDING)
            )
            SELECT symbol,
                ROUND((close / NULLIF(ma20, 0) - 1) * 100, 2) as ma20_dist,
                ROUND((close / NULLIF(ma60, 0) - 1) * 100, 2) as ma60_dist
            FROM ma_data
            WHERE trade_date = ?
              AND ma20 > 0 AND ma60 > 0
        """, [base, end_date]).df()

        if not df.empty:
            # 趋势得分：价格在均线上方给高分，下方给低分
            df["trend_score"] = df.apply(
                lambda r: round(
                    min(100, max(0, 50 + r["ma20_dist"] * 3 + r["ma60_dist"] * 1.5)),
                    1
                ), axis=1
            )
        return df
    finally:
        conn.close()


def compute_drawdown_score(end_date: str) -> pd.DataFrame:
    """
    计算回撤因子（最近 60 日最大回撤）。

    返回:
        DataFrame: symbol, max_dd_60d (%), dd_rank_score
    """
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "daily_kline"):
            return pd.DataFrame()

        base = (pd.to_datetime(end_date) - pd.Timedelta(days=120)
                ).strftime("%Y-%m-%d")

        df = conn.execute("""
            WITH rolling_max AS (
                SELECT symbol, trade_date, close,
                    MAX(close) OVER (PARTITION BY symbol ORDER BY trade_date
                        ROWS 59 PRECEDING) as peak
                FROM daily_kline
                WHERE trade_date >= ?
            ),
            drawdowns AS (
                SELECT symbol, trade_date,
                    (close / NULLIF(peak, 0) - 1) * 100 as dd
                FROM rolling_max
            ),
            max_dd AS (
                SELECT symbol, MIN(dd) as max_dd_60d
                FROM drawdowns
                WHERE trade_date <= ?
                GROUP BY symbol
                HAVING COUNT(*) >= 30
            )
            SELECT symbol, ROUND(max_dd_60d, 2) as max_dd_60d
            FROM max_dd
        """, [base, end_date]).df()

        if not df.empty:
            # 回撤越小分越高
            df["dd_rank_score"] = (
                (1 - (-df["max_dd_60d"]).rank(pct=True)) * 100
            ).round(1)
        return df
    finally:
        conn.close()


def compute_composite_ranking(
    end_date: str = None,
    weights: dict = None,
) -> pd.DataFrame:
    """
    综合多因子排名：动量、波动率、成交量、趋势、回撤。

    参数:
        end_date:    截止日期，None=最新交易日
        weights:     因子权重 dict，默认:
                      momentum=0.30, volatility=0.15, volume=0.20,
                      trend=0.20, drawdown=0.15

    返回:
        DataFrame: symbol, mom_score, vol_score, vol_raw, trend_score,
                   dd_score, composite, rank
    """
    from .database import get_latest_trading_date

    if end_date is None:
        end_date = get_latest_trading_date()
        if end_date is None:
            return pd.DataFrame()

    if weights is None:
        weights = dict(COMPOSITE_DEFAULT_WEIGHTS)

    # 各因子只依赖 end_date，按日缓存（改权重不会触发重扫，只做 ~5200 行加权合并）
    mom = _cached_factor("momentum", end_date, lambda: compute_momentum(end_date))
    vol = _cached_factor("volatility", end_date, lambda: compute_volatility(end_date))
    vol_s = _cached_factor("volume", end_date, lambda: compute_volume_score(end_date))
    trend = _cached_factor("trend", end_date, lambda: compute_trend_factor(end_date))
    dd = _cached_factor("drawdown", end_date, lambda: compute_drawdown_score(end_date))

    # 合并
    merged = mom[["symbol", "mom_5d", "mom_10d", "mom_20d", "mom_60d"]].copy()

    # 动量得分 = 多周期平均收益率的百分位排名
    if not mom.empty:
        # 综合动量: 5d*0.4 + 10d*0.3 + 20d*0.2 + 60d*0.1
        merged["mom_raw"] = (
            mom["mom_5d"].fillna(0) * 0.4 +
            mom["mom_10d"].fillna(0) * 0.3 +
            mom["mom_20d"].fillna(0) * 0.2 +
            mom["mom_60d"].fillna(0) * 0.1
        )
        merged["mom_score"] = merged["mom_raw"].rank(pct=True).clip(0, 1) * 100

    # 波动率得分
    if not vol.empty:
        merged = merged.merge(
            vol[["symbol", "vol_rank_score"]].rename(columns={"vol_rank_score": "vol_score"}),
            on="symbol", how="left"
        )

    # 成交量得分
    if not vol_s.empty:
        merged = merged.merge(
            vol_s[["symbol", "vol5_ratio", "volume_rank_score"]].rename(
                columns={"vol5_ratio": "vol5_ratio", "volume_rank_score": "vol_score_raw"}
            ),
            on="symbol", how="left"
        )

    # 趋势得分
    if not trend.empty:
        merged = merged.merge(
            trend[["symbol", "ma20_dist", "ma60_dist", "trend_score"]],
            on="symbol", how="left"
        )

    # 回撤得分
    if not dd.empty:
        merged = merged.merge(
            dd[["symbol", "max_dd_60d", "dd_rank_score"]].rename(
                columns={"dd_rank_score": "dd_score"}
            ),
            on="symbol", how="left"
        )

    # 统一填充缺失得分
    for col in ["mom_score", "vol_score", "vol_score_raw", "trend_score", "dd_score"]:
        if col in merged.columns:
            merged[col] = merged[col].fillna(50)  # 中庸分

    # 综合得分
    merged["composite"] = (
        merged.get("mom_score", 50) * weights["momentum"] +
        merged.get("vol_score", 50) * weights["volatility"] +
        merged.get("vol_score_raw", 50) * weights["volume"] +
        merged.get("trend_score", 50) * weights["trend"] +
        merged.get("dd_score", 50) * weights["drawdown"]
    ).round(1)

    merged["rank"] = merged["composite"].rank(ascending=False).astype(int)
    merged = merged.sort_values("rank")

    # 精简输出列
    out_cols = [
        "symbol", "rank", "composite",
        "mom_score", "mom_5d", "mom_20d",
        "vol_score", "vol_score_raw", "vol5_ratio",
        "trend_score", "ma20_dist", "ma60_dist",
        "dd_score", "max_dd_60d",
    ]
    out_cols = [c for c in out_cols if c in merged.columns]
    return merged[out_cols].reset_index(drop=True)


def compute_composite_ic_series(
    as_of_dates: list[str],
    forward_periods: tuple = (1, 5, 20),
    min_cross_section: int = 100,
) -> pd.DataFrame:
    """
    综合分「子分」多周期 IC 时间序列 —— 验证「综合分到底有没有用、哪个子分在扛信号」的真正入口。

    流程（as_of_dates 升序）：
      1) 对每个 as_of 日期调一次 compute_composite_ranking(end_date=d)，point-in-time 拿到该日的
         5 个子分（mom_score / vol_score / vol_score_raw / trend_score / dd_score）与 composite；
         若 cr 为空或 len(cr) < min_cross_section，则整日跳过，不计入 n_dates。
      2) 对每个前向周期 p，用「一条 SQL + LEAD 窗口」取该日期之后第 p 个交易日的收盘价，
         前向收益 = close[D+p]/close[D] - 1（起点为 as_of 当日收盘价，非 D+1，与 compute_factor_ic_series
         保持一致的口径）；daily_kline 存的是前复权(qfq)价，这里正是想要的前复权口径。
      3) 对每个目标（5 个子分列 + composite），逐日期算横截面 Pearson IC 与 Spearman RankIC；
         仅当该 (目标, 期) 的有效样本 mask.sum() >= min_cross_section 且非恒数列（nunique>=2）才计入。
      4) 沿时间轴汇总：mean IC、mean RankIC、IC_IR = mean_t/std_t（std 用 ddof=1，n>=2 才有）、
         IC_win_rate = IC_t>0 的占比、n_dates = 该目标在 win_period 上实际参与汇总的日期数。

    注意（与既有 compute_factor_ic_series 的对齐）：n_dates 单列报告的是
    win_period（forward_periods 中含 5 则取 5，否则取首个周期）的日期计数，
    因为 DataFrame 不能有重复列名，而「每目标/每期」的 IC 计数天然不同（最新日期的 p=20 往往没有
    未来数据，只贡献给更短的周期）。若要逐期日期计数，请改用 IC_{p}d 等序列的列组合自行判断。

    返回:
        DataFrame，一个目标一行（顺序：COMPOSITE_SUBSCORES 声明的 5 个子分，最后 composite），列含：
          因子, 列名,
          IC_{p}d, RankIC_{p}d, IC_IR_{p}d, IC_win_rate_{p}d  (每期一组, p in forward_periods)
          n_dates   (win_period 的日期计数)
        `因子` = 注册表 key（momentum/volatility/volume/trend/drawdown）或 "composite"；
        `列名` = 对应输出列名（composite 行则为 "composite"）。
        若无任何日期存活，返回 EMPTY DataFrame。
    """
    if not as_of_dates:
        return pd.DataFrame()

    periods = list(forward_periods)
    sub_targets = list(COMPOSITE_SUBSCORES.items())  # [(key, col), ...] 保持注册表顺序
    targets = sub_targets + [("composite", "composite")]

    # 聚合容器：accum[(target_key, period)] = {"ic": [...], "ric": [...]}
    accum = {(key, p): {"ic": [], "ric": []} for key, _ in targets for p in periods}

    conn = get_connection(read_only=True)
    try:
        for d in as_of_dates:
            cr = compute_composite_ranking(end_date=d)
            if cr is None or cr.empty or len(cr) < min_cross_section:
                continue  # 整日样本不足，直接跳过整日，不计入 n_dates

            # 每个 (date, period) 一条 LEAD SQL，复用 ml_factors 已验证的模式
            fwd_map: dict = {}
            for p in periods:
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
                    fwd_map[p] = pd.Series(np.nan, index=cr["symbol"].values)
                else:
                    r["fwd_ret"] = (r["fwd_close"] / r["close"] - 1) * 100
                    fwd_map[p] = r.set_index("symbol")["fwd_ret"]

            sym_idx = cr["symbol"].values
            for key, col in targets:
                if col not in cr.columns:
                    continue
                vals = pd.to_numeric(cr[col], errors="coerce").reset_index(drop=True)
                for p in periods:
                    fwd = fwd_map[p].reindex(sym_idx).reset_index(drop=True)
                    mask = vals.notna() & fwd.notna()
                    if mask.sum() < min_cross_section:
                        continue  # 该 (目标, 期) 本日不计入（含最新日期 p 尚无未来数据的情况）
                    if vals[mask].nunique() < 2:
                        continue  # 常数/零方差列：corr 为 NaN，会污染均值
                    ic = vals[mask].corr(fwd[mask])
                    ric = vals[mask].rank().corr(fwd[mask].rank())
                    if pd.isna(ic) or pd.isna(ric):
                        continue
                    accum[(key, p)]["ic"].append(float(ic))
                    accum[(key, p)]["ric"].append(float(ric))
    finally:
        conn.close()

    if not any(accum[(key, p)]["ic"] for key, _ in targets for p in periods):
        return pd.DataFrame()

    # 2) 沿时间轴汇总
    win_period = 5 if 5 in periods else periods[0]
    rows = []
    for key, col in targets:
        row = {"因子": key, "列名": col}
        for p in periods:
            ic_list = accum[(key, p)]["ic"]
            ric_list = accum[(key, p)]["ric"]
            n = len(ic_list)
            row[f"IC_{p}d"] = round(float(np.mean(ic_list)), 4) if n >= 1 else None
            row[f"RankIC_{p}d"] = round(float(np.mean(ric_list)), 4) if n >= 1 else None
            if n >= 2:
                mean_t = float(np.mean(ic_list))
                std_t = float(np.std(ic_list, ddof=1))
                row[f"IC_IR_{p}d"] = round(mean_t / std_t, 4) if std_t > 0 else None
            else:
                row[f"IC_IR_{p}d"] = None
            row[f"IC_win_rate_{p}d"] = (
                round(float(np.mean([1 if v > 0 else 0 for v in ic_list])), 4)
                if n >= 1 else None
            )
            # 以下为「显著性」附加列（不影响既有列）
            row[f"IC_std_{p}d"] = (
                round(float(np.std(ic_list, ddof=1)), 4) if n >= 2 else None
            )
            row[f"IC_median_{p}d"] = (
                round(float(np.median(ic_list)), 4) if n >= 1 else None
            )
            if n >= 2:
                std_t = float(np.std(ic_list, ddof=1))
                row[f"IC_t_{p}d"] = (
                    round(float(np.mean(ic_list) / std_t * np.sqrt(n)), 4)
                    if std_t > 0 else None
                )
            else:
                row[f"IC_t_{p}d"] = None
            row[f"n_dates_{p}d"] = n
        row["n_dates"] = len(accum[(key, win_period)]["ic"])
        rows.append(row)

    return pd.DataFrame(rows)


def suggest_weights_from_ic(
    ic_df: pd.DataFrame,
    period: int = 5,
    metric: str = "IC_IR",
    cap: float = 0.5,
    min_dates: int = 3,
) -> pd.DataFrame:
    """
    把 compute_composite_ic_series 测出的 IC 证据，转成「可辩护」的权重建议；并用显著性门限
    (MIN_SIGNIF_T) 显式区分「噪声」与「真信号」，避免在小样本上过拟合。

    纯函数，不碰数据库。流程：
      - 取值列 = f"{metric}_{period}d"；若该列不在 ic_df 中 → 抛 ValueError（列出可用列）。
      - t 统计量：优先取 `IC_t_{period}d` 列；若该列缺失，由 `IC_IR_{period}d * sqrt(max(n_dates,1))`
        推导；两者皆不可用则 t=NaN，且**绝不**声称显著。
      - 只看 5 个子分行（排除 composite 行）。逐行分类（样本不足 优先于一切）：
          样本不足      当 n_dates < min_dates 或 指标值 NaN；
          正向(显著)    指标值 > 0 且 |t| >= MIN_SIGNIF_T；
          正向(不显著)  指标值 > 0 且 |t| <  MIN_SIGNIF_T；
          反向(显著)    指标值 <= 0 且 |t| >= MIN_SIGNIF_T；
          反向(不显著)  指标值 <= 0 且 |t| <  MIN_SIGNIF_T。
      - `建议权重`（保持原 IC 加权口径，与显著性无关）：仅把「正向」指标值归一化到和 1.0，
        非正向行记 0；再施加 cap（先 clip 再整体 renormalize 一次，仍超上限则写在 说明 里）。
        这是「如果你非要拟合这 7 个噪声点」会得到的数，不主张据此行动。
      - `稳健建议权重`（要据此行动的数），确定性规则：
          sig_pos = 方向==正向(显著) 的行；sig_neg = 方向==反向(显著) 的行。
          若两者皆无（无任何显著证据）：稳健建议权重_i = 当前权重_i，归一化到和 1.0
            —— 维持现状，不凭无证据重定权；每行 说明 写明证据不足以据此重定权。
          若至少一个存在：证据系数 k_i =
             正向(显著) -> |t_i| / MIN_SIGNIF_T   (>=1，越显著放大越多)
             反向(显著) -> 0.0                     (显著为负则剔除该子分权重)
             其余(不显著/样本不足) -> 1.0          (维持现状权重)
          然后 w_i = 当前权重_i * k_i，归一化到和 1.0。
          退化情形（全部为反向(显著)，分母=0）：同样维持现状并说明。
        两支都从「当前权重」派生，故未获证据支撑的子分永远不会被噪声悄悄重定权。
      - `显著性` ∈ {显著(|t|>=2), 不显著(|t|<2), 样本不足}；`t统计量` = t（4 位小数）。
      - 小样本警示：n_dates < 20 时，每行 说明 追加「仅 N 期样本，…IC 不显著/样本偏少，不足以据此重定权」。
      - `等权参考` = 1/5，作为高噪声时的稳健基线对照。

    返回:
        DataFrame，一个子分一行，列序：
        子分, 列名, {metric}_{period}d, 方向, 显著性, t统计量, 建议权重, 稳健建议权重,
        等权参考, 当前权重, 差值(建议-当前), 说明, 差值(稳健-当前)
        `当前权重` 来自 COMPOSITE_DEFAULT_WEIGHTS。
    """
    value_col = f"{metric}_{period}d"
    if value_col not in ic_df.columns:
        avail = [c for c in ic_df.columns]
        raise ValueError(f"ic_df 缺少必需的列 {value_col!r}；可用列：{avail}")

    t_col = f"IC_t_{period}d"
    ir_col = f"IC_IR_{period}d"

    sub_keys = list(COMPOSITE_SUBSCORES.keys())
    rows_src = ic_df[ic_df["因子"].isin(sub_keys)]
    out_cols = [
        "子分", "列名", value_col, "方向", "显著性", "t统计量",
        "建议权重", "稳健建议权重", "等权参考", "当前权重",
        "差值(建议-当前)", "说明", "差值(稳健-当前)",
    ]
    if rows_src.empty:
        return pd.DataFrame(columns=out_cols)

    eq = 1.0 / len(sub_keys)
    recs = []
    for _, r in rows_src.iterrows():
        key = r["因子"]
        col = r["列名"]
        val = r[value_col]
        nd = r.get("n_dates", 0)
        cur = float(COMPOSITE_DEFAULT_WEIGHTS[key])

        # t 统计量：优先 IC_t 列，否则由 IC_IR*sqrt(n) 推导；都不可用则 NaN（绝不显著）
        t = np.nan
        if t_col in ic_df.columns and not pd.isna(r.get(t_col)):
            t = float(r[t_col])
        elif ir_col in ic_df.columns and not pd.isna(r.get(ir_col)):
            t = float(r[ir_col]) * np.sqrt(max(float(nd), 1.0))

        insufficient = (pd.isna(nd) or float(nd) < min_dates) or pd.isna(val)
        rec = {
            "子分": key, "列名": col,
            value_col: (None if pd.isna(val) else float(val)),
            "当前权重": cur, "等权参考": eq,
            "_val": None, "_t": t, "_nd": float(nd), "建议权重": 0.0,
        }
        if insufficient:
            rec["方向"] = "样本不足"
            rec["显著性"] = "样本不足"
            if (not pd.isna(nd)) and float(nd) < min_dates:
                rec["说明"] = f"仅 {int(nd)} 期样本，结论不可靠"
            else:
                rec["说明"] = "指标缺失（NaN），无法评估"
        elif float(val) > 0:
            if (not pd.isna(t)) and abs(t) >= MIN_SIGNIF_T:
                rec["方向"] = "正向(显著)"; rec["显著性"] = "显著(|t|>=2)"
            else:
                rec["方向"] = "正向(不显著)"; rec["显著性"] = "不显著(|t|<2)"
            rec["_val"] = float(val)
            rec["说明"] = ""
        else:
            if (not pd.isna(t)) and abs(t) >= MIN_SIGNIF_T:
                rec["方向"] = "反向(显著)"; rec["显著性"] = "显著(|t|>=2)"
            else:
                rec["方向"] = "反向(不显著)"; rec["显著性"] = "不显著(|t|<2)"
            rec["说明"] = f"{metric} 为负（方向无效），当前正向加权方向存疑，考虑取反或剔除"
        recs.append(rec)

    # 建议权重（naive IC 加权，保持原逻辑，与显著性无关）
    positives = [r for r in recs if r["_val"] is not None]
    if positives:
        total = sum(r["_val"] for r in positives)
        for r in positives:
            r["_raw_w"] = r["_val"] / total  # 和为 1.0
        for r in positives:
            r["_clipped_w"] = min(r["_raw_w"], cap)
        s = sum(r["_clipped_w"] for r in positives)
        for r in positives:
            w = r["_clipped_w"] / s
            r["建议权重"] = w
            if w > cap + 1e-12:
                r["说明"] = f"被 cap={cap} 截断（仍超上限）"
            else:
                r["说明"] = "正向有效，按证据加权"
            r["差值(建议-当前)"] = round(w - r["当前权重"], 6)

    # 稳健建议权重（显著性驱动）
    sig_pos = [r for r in recs if r["方向"] == "正向(显著)"]
    sig_neg = [r for r in recs if r["方向"] == "反向(显著)"]
    if not sig_pos and not sig_neg:
        norm = sum(r["当前权重"] for r in recs)
        for r in recs:
            r["稳健建议权重"] = r["当前权重"] / norm
            if "证据不足" not in r["说明"]:
                r["说明"] = "证据不足：无可靠正向信号，无法给出权重建议"
    else:
        for r in recs:
            if r["方向"] == "正向(显著)":
                k = abs(r["_t"]) / MIN_SIGNIF_T  # >= 1
            elif r["方向"] == "反向(显著)":
                k = 0.0
            else:
                k = 1.0
            r["_k"] = k
        s = sum(r["当前权重"] * r["_k"] for r in recs)
        if s <= 1e-15:  # 全部反向(显著) 等退化：无处可加权，维持现状
            norm = sum(r["当前权重"] for r in recs)
            for r in recs:
                r["稳健建议权重"] = r["当前权重"] / norm
                if "证据不足" not in r["说明"]:
                    r["说明"] = "证据不足：全部子分显著为负，无法据此正向重定权"
        else:
            for r in recs:
                r["稳健建议权重"] = (r["当前权重"] * r["_k"]) / s

    # 终态：t统计量、差值列、小样本警示
    for r in recs:
        r["t统计量"] = (round(float(r["_t"]), 4) if not pd.isna(r["_t"]) else None)
        r["差值(建议-当前)"] = round(r["建议权重"] - r["当前权重"], 6)
        r["差值(稳健-当前)"] = round(r["稳健建议权重"] - r["当前权重"], 6)
        nd = r["_nd"]
        if nd < 20:
            if (not pd.isna(r["_t"])) and abs(r["_t"]) >= MIN_SIGNIF_T:
                caveat = f"仅 {int(nd)} 期样本（<20），|t|={abs(r['_t']):.2f}>=2 但样本偏少，结论仍偏弱"
            else:
                caveat = f"仅 {int(nd)} 期样本，|t|={abs(r['_t']):.2f}<{MIN_SIGNIF_T:.0f}，IC 不显著，不足以据此重定权"
            if "期样本" not in r["说明"]:
                r["说明"] = (r["说明"] + "；" if r["说明"] else "") + caveat

    out = pd.DataFrame([{k: r.get(k) for k in out_cols} for r in recs])
    return out


def compute_upside_score(df: pd.DataFrame) -> pd.Series:
    """⚠️ 已废弃（deprecated），请勿在新的 UI/排序里使用。

    旧版「值博率」单一混合分：内部同时装了「资金追捧(动量)」和「未涨(反转)」两套相反哲学，
    且 capital_inflow 用 log10/9*27 固定映射导致中位股已拿 23/27（饱和）、有效区间仅约 34~87、
    实际是大市值/流动性代理、TOP15 全是大票。

    已由两个方向相反、各自单调的独立评分取代：
        - compute_trend_score  顺势分（已在走强、资金在追）
        - compute_ambush_score 埋伏分（尚未启动、位置低、缩量、便宜）
    本函数仅作为兼容别名保留，供 data/screener.py 的 smart_screen 旧分支调用，避免漏改的调用方直接崩。

    因子: 资金流入(27%) + 净流入占比(17%) + 涨幅合理性(16%) + 技术面(15%) +
          换手(10%) + 盈利能力(10%) + 估值(5%)
    """
    idx = df.index

    # 1. 资金流入强度 (0-27) — 用总流入资金衡量
    total_inflow = df.get("capital_inflow", pd.Series(0, index=idx)).fillna(0)
    inflow_score = (np.log10(total_inflow.clip(lower=0) + 1) / 9.0 * 27).clip(0, 27)

    # 2. 净流入占比 (0-17) — main_capital 净额 / (总流入+总流出)
    cap_in = df.get("capital_inflow", pd.Series(0, index=idx)).fillna(0)
    cap_out = df.get("capital_outflow", pd.Series(0, index=idx)).fillna(0)
    cap_net = df.get("main_capital", pd.Series(0, index=idx)).fillna(0)
    total_flow = cap_in + cap_out
    net_pct = np.where(total_flow > 0, cap_net / total_flow * 100, 0)
    net_pct = pd.Series(net_pct, index=idx).clip(-20, 20)
    # 正向净流入得分高
    pct_score = ((net_pct + 20) / 40 * 17).clip(0, 17)

    # 3. 涨幅合理性 (0-16)
    pct_change = df.get("pct_change", pd.Series(0, index=idx)).fillna(0)
    chg_score = pd.Series(0.0, index=idx)
    chg_score[(pct_change >= 0) & (pct_change < 3)] = 16
    chg_score[(pct_change >= 3) & (pct_change < 5)] = 12
    chg_score[(pct_change >= -2) & (pct_change < 0)] = 9
    chg_score[(pct_change >= 5) & (pct_change < 8)] = 6
    chg_score[(pct_change >= -5) & (pct_change < -2)] = 4
    chg_score[pct_change >= 8] = 2
    chg_score[pct_change < -5] = 2

    # 4. 技术面 (0-15)
    high = df.get("high", pd.Series(0, index=idx)).fillna(0)
    low = df.get("low", pd.Series(0, index=idx)).fillna(0)
    price = df.get("price", pd.Series(0, index=idx)).fillna(0)
    prev_close = df.get("prev_close", pd.Series(0, index=idx)).fillna(0)
    tr = df.get("turnover_rate", pd.Series(0, index=idx)).fillna(0)
    main_cap = df.get("main_capital", pd.Series(0, index=idx)).fillna(0)

    hl_range = (high - low).replace(0, np.nan)
    intraday_strength = ((price - low) / hl_range * 4).fillna(2).clip(0, 4)

    amplitude = ((high - low) / prev_close.replace(0, np.nan) * 100).fillna(0)
    amp_score = pd.Series(0.0, index=idx)
    amp_score[amplitude.between(2, 8)] = 3
    amp_score[amplitude.between(1, 2) | amplitude.between(8, 12)] = 2
    amp_score[amplitude.between(0.5, 1)] = 1

    is_up = pct_change >= 0
    is_down = pct_change < 0
    high_tr = tr >= 3
    mid_tr = (tr >= 1) & (tr < 3)
    low_tr = tr < 1
    vp_score = pd.Series(1.0, index=idx)
    vp_score[is_up & high_tr] = 4
    vp_score[is_up & mid_tr] = 3
    vp_score[is_up & low_tr] = 1
    vp_score[is_down & low_tr] = 2
    vp_score[is_down & mid_tr] = 1
    vp_score[is_down & high_tr] = 0

    main_in = main_cap > 0
    main_out = main_cap < 0
    div_score = pd.Series(2.0, index=idx)
    div_score[is_up & main_in] = 4
    div_score[is_up & main_out] = 0
    div_score[is_down & main_in] = 3
    div_score[is_down & main_out] = 1

    # 5. 换手活跃度 (0-10)
    tr_score = pd.Series(0.0, index=idx)
    tr_score[tr.between(2, 5)] = 10
    tr_score[tr.between(1, 2) | tr.between(5, 8)] = 7
    tr_score[tr.between(0.5, 1) | tr.between(8, 12)] = 4
    tr_score[tr.between(0.2, 0.5) | tr.between(12, 20)] = 1

    # 6. 盈利能力 (0-10)
    roe = df.get("roe", pd.Series(0, index=idx)).fillna(0)
    profit_growth = df.get("profit_growth", pd.Series(0, index=idx)).fillna(0)
    gross_margin = df.get("gross_margin", pd.Series(0, index=idx)).fillna(0)
    roe_score = pd.Series(0.0, index=idx)
    roe_score[roe > 15] = 4
    roe_score[roe.between(10, 15)] = 3
    roe_score[roe.between(5, 10)] = 2
    roe_score[roe.between(0, 5)] = 1
    growth_score = pd.Series(0.0, index=idx)
    growth_score[profit_growth > 50] = 3
    growth_score[profit_growth.between(20, 50)] = 2
    growth_score[profit_growth.between(0, 20)] = 1
    margin_score = pd.Series(0.0, index=idx)
    margin_score[gross_margin > 40] = 3
    margin_score[gross_margin.between(20, 40)] = 2
    margin_score[gross_margin.between(10, 20)] = 1

    # 7. 估值 (0-5)
    pe = df.get("pe", pd.Series(0, index=idx)).fillna(0)
    pe_score = pd.Series(0.0, index=idx)
    pe_score[(pe > 0) & (pe < 30)] = 5
    pe_score[(pe >= 30) & (pe < 60)] = 3
    pe_score[(pe >= 60) & (pe < 100)] = 1

    total = (inflow_score + pct_score + chg_score + intraday_strength +
             amp_score + vp_score + div_score + tr_score + roe_score + growth_score +
             margin_score + pe_score)
    return total.round(1)


def _pct_rank(s: pd.Series) -> pd.Series:
    """横截面百分位排名 (0-1)，NaN 填 0.5（中性）。

    核心作用：消除量纲、避免饱和——capital_inflow 这类量纲极大的项改用全市场分位打分，
    动态范围被真正用满；且天然对绝对值不敏感（缓解大市值代理问题）。
    """
    s = s.astype(float)
    return s.rank(pct=True, method="average").fillna(0.5)


def _assemble_score(comps: dict, WEIGHTS: dict, missing: list,
                    score_name: str, idx, return_components: bool):
    """把各档百分位按归一化权重合并成总分（0-100）。

    - 某档源列缺失 → 该档 weight 归 0、剩余档重新归一化（不抛异常、不静默给 0 分）。
    - 每档贡献 = 该档百分位 * 归一化权重 * 100；无缺列时归一化权重 = 权重/100，
      故 s_* = 百分位 * 权重，各档加总 = 总分（容差 0.1）。
    """
    active = {k: v for k, v in comps.items() if v is not None}
    total_w = sum(WEIGHTS[k] for k in active)
    if total_w <= 0:
        # 全部缺列：中性 50
        base = pd.Series(50.0, index=idx)
        if return_components:
            out = pd.DataFrame({score_name: base}, index=idx)
            out["_missing"] = ",".join(missing)
            return out
        return base

    norm_w = {k: WEIGHTS[k] / total_w for k in active}
    contrib = {k: active[k] * (norm_w[k] * 100) for k in active}
    total = sum(contrib.values()).round(1)

    if return_components:
        out = pd.DataFrame(index=idx)
        for k in WEIGHTS:
            out[k] = contrib.get(k, pd.Series(np.nan, index=idx)).round(2)
        out[score_name] = total
        out["_missing"] = ",".join(missing)
        return out
    return total


def _finalize_score(out, df: pd.DataFrame, score_name: str, neutralize: bool,
                    idx, return_components: bool):
    """把 ``_assemble_score`` 的输出做最终处理：可选的行业 + 市值中性化。

    返回列契约（``return_components=True``，即返回 DataFrame 时）：
        s_*                    各档贡献（百分位 × 归一化权重 × 100），可单独取出
        {score_name}_raw       各档加总 = **未中性化**的原始分（容差 0.1）
        {score_name}           **最终分**：``neutralize=True`` 时为中性分，否则等同 _raw
        _missing               因缺列被降级的档名（逗号分隔，无则空串）
        _neutralized           本次实际生效的中性化项（人话描述；neutralize=False 时为空串）

    ``neutralize=False`` 时不额外计算，``{score_name} == {score_name}_raw``。
    中性化细节见 ``data/neutralize.py``（OLS 回归掉行业哑变量 + log10(市值)，取残差再
    按横截面百分位映射回 0-100）。
    """
    if not return_components:
        return neutralize_series(out, df) if neutralize else out

    comp = out
    comp[f"{score_name}_raw"] = comp[score_name]
    if neutralize:
        res = neutralize_score(comp[f"{score_name}_raw"], df)
        comp[score_name] = res.score
        neu_note = res.describe()
    else:
        neu_note = ""
    comp["_neutralized"] = neu_note

    # 固定列顺序：各档 → _raw → 最终分 → _missing → _neutralized
    _meta = {score_name, f"{score_name}_raw", "_missing", "_neutralized"}
    order = [c for c in comp.columns if c not in _meta]
    order += [f"{score_name}_raw", score_name, "_missing", "_neutralized"]
    return comp[order]


def compute_trend_score(df: pd.DataFrame, return_components: bool = False,
                        neutralize: bool = True) -> pd.Series | pd.DataFrame:
    """顺势分（0-100）：奖励「已在走强、资金在追」的标的（实时快照口径）。

    与同模块基于历史 K 线的 compute_trend_factor(end_date) 完全无关：本函数接收实时快照
    DataFrame、做横截面分位打分；compute_trend_factor 接收 end_date 字符串、算 MA 偏离度，
    是 compute_composite_ranking 的输入组件。两者返回列都叫 trend_score 但语义不同。

    设计意图（直击旧版 compute_upside_score 两大病灶）：
    1. 不饱和对极大项：capital_inflow / main_capital 用横截面百分位（_pct_rank）而非
       log10/9*27 固定映射，使每项在全市场动态范围真正用满。
    2. 不变成大市值代理：资金类档用「相对强度」= 流量 / 市值（size-neutral），
       TOP 不再被大票垄断（见自测）。

    各档权重（必须加总 = 100）：
        s_chg    涨幅动量        22   pct_change 为正且不过热；≥8% 封顶折扣(追高)
        s_inflow 资金流入强度     18   capital_inflow / market_cap 的百分位（相对强度）
        s_net    主力净流入       15   main_capital / market_cap 的百分位（相对强度）
        s_netpct 净流入占比       15   main_capital / 总流量 的百分位
        s_turn   换手活跃         15   turnover_rate 越高越活跃
        s_pos    日内位置(近高)   15   price 接近 high
    ---------------------------------------------------- 100

    方向约定（顺势 = 单调正向）：涨幅为正且不过热、主力净流入、资金流入强、换手活跃、
    站上/接近高点 → 高分；涨幅 ≥8%（追高过热）封顶折扣，但不像旧版把「涨 2%」当满分。

    neutralize : bool，默认 True
        对总分做**行业 + 市值中性化**（用户决策：默认开启）。做法是 OLS 回归掉
        行业哑变量 + log10(市值) 后取残差，再按横截面百分位映射回 0-100。
        实测效果：分数与 log10(市值) 的相关从 +0.112 压到 +0.006，
        行业哑变量对分数的 R² 从 0.104 压到 0.001。
        df 缺 industry / market_cap 时**如实降级**（该项不生效，写入 ``_neutralized`` 可查），
        不做伪中性化、也不抛异常。中性化细节见 ``data/neutralize.py``。

    return_components=True 返回 DataFrame，列契约（各档可单独取出，供中性化/诊断用）：
        s_chg, s_inflow, s_net, s_netpct, s_turn, s_pos —— 每列 = 该档百分位 * 归一化权重 * 100
        trend_score_raw —— 各档加总 = **未中性化**的原始分（容差 0.1）
        trend_score     —— **最终分**：neutralize=True 时为中性分，否则等同 _raw
        _missing        —— 因缺列被降级的档名（逗号分隔，无则空串 ""）
        _neutralized    —— 本次实际生效的中性化项（人话描述；neutralize=False 时为空串）
    无缺列时归一化权重 = 权重/100，故 s_* = 百分位 * 权重，可还原原始百分位 = s_* / 权重。

    容错：df 缺某档源列 → 该档给中性分(不计入)并将权重归 0，剩余档重新归一化；不抛异常、
    不静默给 0 分（0 分会把缺数据股票打成最差，属隐性偏差）。缺哪列写入 _missing 可查。
    """
    WEIGHTS = {"s_chg": 22, "s_inflow": 18, "s_net": 15, "s_netpct": 15, "s_turn": 15, "s_pos": 15}
    assert sum(WEIGHTS.values()) == 100, "trend 权重必须加总 = 100"

    idx = df.index
    missing = []

    # 1. 涨幅动量（封顶折扣，避免追高）
    if "pct_change" in df.columns:
        pct = df["pct_change"].astype(float)
        chg = pd.Series(0.0, index=idx)
        chg[pct <= -3] = 0.0
        m = (pct > -3) & (pct < 0);  chg[m] = (pct[m] + 3) / 3 * 0.4
        m = (pct >= 0) & (pct <= 8); chg[m] = 0.4 + pct[m] / 8 * 0.6
        m = pct > 8;                  chg[m] = (1.0 - (pct[m] - 8).clip(upper=10) * 0.03).clip(lower=0.6)
        s_chg = _pct_rank(chg)
    else:
        s_chg = None; missing.append("s_chg")

    # 2. 资金流入强度（相对市值，size-neutral）
    if "capital_inflow" in df.columns:
        if "market_cap" in df.columns:
            mc = df["market_cap"].astype(float).replace(0, np.nan)
            raw = (df["capital_inflow"].astype(float) / mc).fillna(df["capital_inflow"].astype(float))
        else:
            raw = df["capital_inflow"].astype(float)
        s_inflow = _pct_rank(raw)
    else:
        s_inflow = None; missing.append("s_inflow")

    # 3. 主力净流入（相对市值，size-neutral）
    if "main_capital" in df.columns:
        if "market_cap" in df.columns:
            mc = df["market_cap"].astype(float).replace(0, np.nan)
            raw = (df["main_capital"].astype(float) / mc).fillna(df["main_capital"].astype(float))
        else:
            raw = df["main_capital"].astype(float)
        s_net = _pct_rank(raw)
    else:
        s_net = None; missing.append("s_net")

    # 4. 净流入占比
    if {"capital_inflow", "capital_outflow", "main_capital"} <= set(df.columns):
        cin = df["capital_inflow"].astype(float)
        cout = df["capital_outflow"].astype(float)
        cnet = df["main_capital"].astype(float)
        tot = (cin + cout).replace(0, np.nan)
        netpct = (cnet / tot).fillna(0.0)
        s_netpct = _pct_rank(netpct)
    else:
        s_netpct = None; missing.append("s_netpct")

    # 5. 换手活跃
    if "turnover_rate" in df.columns:
        s_turn = _pct_rank(df["turnover_rate"].astype(float).clip(lower=0))
    else:
        s_turn = None; missing.append("s_turn")

    # 6. 日内位置（接近高点 = 强）
    if {"price", "high", "low"} <= set(df.columns):
        price = df["price"].astype(float)
        high = df["high"].astype(float)
        low = df["low"].astype(float)
        rng = (high - low).replace(0, np.nan)
        pos = ((price - low) / rng).fillna(0.5).clip(0, 1)
        s_pos = _pct_rank(pos)
    else:
        s_pos = None; missing.append("s_pos")

    comps = {"s_chg": s_chg, "s_inflow": s_inflow, "s_net": s_net,
             "s_netpct": s_netpct, "s_turn": s_turn, "s_pos": s_pos}
    out = _assemble_score(comps, WEIGHTS, missing, "trend_score", idx, return_components)
    return _finalize_score(out, df, "trend_score", neutralize, idx, return_components)


def compute_ambush_score(df: pd.DataFrame, return_components: bool = False,
                         neutralize: bool = True) -> pd.Series | pd.DataFrame:
    """埋伏分（0-100）：奖励「尚未启动、位置低、缩量、便宜」的标的。

    与顺势分方向相反且单调：已大涨(≥5%)、换手过热、主力大幅净流出 → 低分。

    各档权重（必须加总 = 100）：
        s_chg   温和涨幅       25   pct_change 在 -5%~+1% 温和区间高分；≥5% 给 0
        s_turn  缩量           20   turnover_rate 越低越好（安静）
        s_pos   低位置         20   price 接近 low 而非 high
        s_pe    低估值PE       15   pe 越低越好（亏损给中性）
        s_pb    低估值PB       10   pb 越低越好
        s_qual  质量健康       10   roe / gross_margin 为正且健康
    ------------------------------------------------ 100

    方向约定（埋伏 = 单调反向）：pct_change 在 -5%~+1% 最佳；price 接近 low；turnover_rate 低；
    pe/pb 低；roe/gross_margin 为正 → 高分。已大涨 / 过热 / 主力净流出 → 低分。

    neutralize : bool，默认 True —— 含义与效果同 ``compute_trend_score``。

    return_components 列契约同 ``compute_trend_score``：s_chg/s_turn/s_pos/s_pe/s_pb/s_qual
    每列 = 该档百分位 * 归一化权重 * 100；``ambush_score_raw`` = 各档加总（未中性化）；
    ``ambush_score`` = 最终分（neutralize=True 时为中性分）；``_missing`` 记录缺列档名，
    ``_neutralized`` 记录实际生效的中性化项。缺列降级规则同顺势分
    （中性、权重归 0、剩余档重新归一化）。
    """
    WEIGHTS = {"s_chg": 25, "s_turn": 20, "s_pos": 20, "s_pe": 15, "s_pb": 10, "s_qual": 10}
    assert sum(WEIGHTS.values()) == 100, "ambush 权重必须加总 = 100"

    idx = df.index
    missing = []

    # 1. 温和涨幅（已启动的给 0）
    if "pct_change" in df.columns:
        pct = df["pct_change"].astype(float)
        chg = pd.Series(0.0, index=idx)
        chg[pct >= 5] = 0.0
        m = (pct >= 1) & (pct < 5);  chg[m] = 0.5 - (pct[m] - 1) / 4 * 0.5
        m = (pct >= 0) & (pct < 1);  chg[m] = 1.0 - pct[m] * 0.5
        m = (pct >= -3) & (pct < 0); chg[m] = 1.0
        m = (pct >= -5) & (pct < -3); chg[m] = 0.6 + (pct[m] + 5) / 2 * 0.4
        m = pct < -5;                 chg[m] = (0.6 + (pct[m] + 5) * 0.1).clip(lower=0.0)
        s_chg = _pct_rank(chg)
    else:
        s_chg = None; missing.append("s_chg")

    # 2. 缩量（低换手）
    if "turnover_rate" in df.columns:
        s_turn = _pct_rank(-df["turnover_rate"].astype(float).clip(lower=0))
    else:
        s_turn = None; missing.append("s_turn")

    # 3. 低位置（接近 low）
    if {"price", "high", "low"} <= set(df.columns):
        price = df["price"].astype(float)
        high = df["high"].astype(float)
        low = df["low"].astype(float)
        rng = (high - low).replace(0, np.nan)
        pos = ((price - low) / rng).fillna(0.5).clip(0, 1)
        s_pos = _pct_rank(-pos)
    else:
        s_pos = None; missing.append("s_pos")

    # 4. 低估值 PE（亏损 → 中性 NaN）
    if "pe" in df.columns:
        pe = df["pe"].astype(float)
        raw = -(pe.where(pe > 0))
        s_pe = _pct_rank(raw)
    else:
        s_pe = None; missing.append("s_pe")

    # 5. 低估值 PB
    if "pb" in df.columns:
        pb = df["pb"].astype(float)
        raw = -(pb.where(pb > 0))
        s_pb = _pct_rank(raw)
    else:
        s_pb = None; missing.append("s_pb")

    # 6. 质量健康（roe / gross_margin 为正且健康）
    if {"roe", "gross_margin"} <= set(df.columns):
        roe = df["roe"].astype(float).clip(lower=0, upper=30)
        gm = df["gross_margin"].astype(float).clip(lower=0, upper=60)
        qual = roe / 30 * 0.5 + gm / 60 * 0.5
        s_qual = _pct_rank(qual)
    else:
        s_qual = None; missing.append("s_qual")

    comps = {"s_chg": s_chg, "s_turn": s_turn, "s_pos": s_pos,
             "s_pe": s_pe, "s_pb": s_pb, "s_qual": s_qual}
    out = _assemble_score(comps, WEIGHTS, missing, "ambush_score", idx, return_components)
    return _finalize_score(out, df, "ambush_score", neutralize, idx, return_components)
