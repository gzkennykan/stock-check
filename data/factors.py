"""
多因子选股评分模块 — 基于 DuckDB 的 SQL 窗口函数，在全市场股票上计算因子得分
此外包含实时快照维度的上涨值博率评分 _compute_upside_score
"""
import numpy as np
import pandas as pd
from .database import get_connection, _table_exists, _cached
from .neutralize import neutralize_score, neutralize_series

# 因子结果缓存 TTL（秒）：各因子只依赖 end_date，结果按日缓存避免每次交互全表重扫。
_FACTOR_TTL = 1800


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
    计算全市场波动率因子（滚动 std × 年化 √252）。

    返回:
        DataFrame: symbol, vol_20d (年化波动率 %), vol_rank_score (0-100)
    """
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "daily_kline"):
            return pd.DataFrame()

        base = pd.to_datetime(end_date) - pd.Timedelta(days=60)
        base = base.strftime("%Y-%m-%d")

        df = conn.execute("""
            WITH rets AS (
                SELECT symbol, trade_date,
                    (close - LAG(close, 1) OVER (PARTITION BY symbol ORDER BY trade_date))
                    / NULLIF(LAG(close, 1) OVER (PARTITION BY symbol ORDER BY trade_date), 0) as daily_ret
                FROM daily_kline
                WHERE trade_date >= ?
            )
            SELECT symbol, ROUND(STDDEV_SAMP(daily_ret) * SQRT(252) * 100, 2) as vol_20d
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
        weights = {
            "momentum": 0.30,
            "volatility": 0.15,
            "volume": 0.20,
            "trend": 0.20,
            "drawdown": 0.15,
        }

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
