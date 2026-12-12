"""主力资金强度因子（腾讯源）—— 极端流入**过滤器**，不是选股信号。

因子定义
========
``mf_strength = N 日累计主力净流入 / N 日累计成交额``（默认 N=5）

用比值而非绝对额，是为了绕开数据源量级差异：``fund_flow_daily_tx``（腾讯）的
主力净额中位数只有 ``fund_flow_daily``（东财）的一半（472 万 vs 944 万），
两源 ``main_net`` 相关系数仅 0.51，**绝对值不可跨源比较**；而比值是同一源内的
无量纲量，天然可跨股比较（实测 100% 落在 [-1,1]，中位数 4.2%）。

实测结论（2026-06-01~11-20，118 个交易日，613,407 行，5,222 只）
================================================================
形状是**倒 U**，不是单调：中间组（D4~D7）最好，两端都差。

十分组超额收益（相对当日横截面均值，20 日前瞻，bps）::

    D1=  -6.3   D2= +36.6   D3= +40.5   D4= +40.8   D5= +45.4
    D6= +31.1   D7= +18.9   D8= -15.6   D9= -69.4   D10= -121.8
    中间四组 = +34.0，D10 - 中间 = **-155.9 bps**

三层稳健性检验（每层都独立成立）：

* 剔除当日涨幅 >9.5%（涨停）：D10-中间 = **-133.9 bps**（保留 85.9%）
  ⇒ 不是「涨停股代理」。
* 剔除 |涨幅| >5%（全样本 88%）：D10-中间 = **-121.2 bps**。
* 按过去 20 日动量分三层，层内 D10-中间分别为 **-76.8 / -106.3 / -54.0 bps**
  ⇒ 3/3 一致为负，且因子与动量秩相关仅 +0.20，**独立于动量**。

IC 检验（日度 Spearman，按交易日聚类）::

    C / r1   IC=-0.0168  NW-t=-2.82   IC>0=37.7%
    C / r5   IC=-0.0157  NW-t=-1.47   （不显著）
    C / r20  IC=-0.0391  NW-t=-2.93   IC>0=25.3%

🔴 **必须注意的重叠偏差**：5 日窗口 + 20 日前瞻严重重叠，普通 t 值虚高。
Newey-West(lag=4) 修正后 r5 由显著变**不显著**；非重叠取样（每 5 日取 1 次，
n=19）后 r20 的 t 仅 **-1.88**。⇒ **统计显著性不稳健，别当铁律。**

怎么用
======
✅ **剔除极端流入股**（D10，按日横截面 ≥90 分位）—— 这是唯一被三层检验支持的用法。
❌ **不要**当单调 alpha 因子做多空：中间组最好、两端都差，Q5-Q1 价差接近 0 甚至为负。
❌ **不要**用绝对值跨源比较（腾讯 vs 东财量级差 2 倍）。

局限（勿忽略）
==============
* **样本内**：只有 118 个交易日、单一市场环境（期间市场整体下跌），未做 walk-forward。
* 未计交易成本（双边约 0.312%/笔，见项目记忆）。
* 非重叠后有效观测仅 19 个，统计力弱。
* 因子已被证实与「主力大幅流入 → 短期见顶」的派发逻辑一致，但**无法区分**
  「真派发」与「主力建仓后继续涨」。

数据依赖
========
``fund_flow_daily_tx``（腾讯，2026-06-01~11-20 已 100% 覆盖 5,222 只）
+ ``daily_kline``（``amount`` 成交额、``close`` 前复权价）。
"""
from __future__ import annotations

import duckdb
import pandas as pd

__all__ = [
    "DEFAULT_WINDOW",
    "EXTREME_QUANTILE",
    "compute_mf_strength",
    "flag_extreme_inflow",
]

#: 累计窗口（交易日）。5 日为实测最优（1 日噪声大、20 日窗口重叠更严重）。
DEFAULT_WINDOW: int = 5

#: 极端流入判定分位（按日横截面）。0.9 ⇒ D10，实测 20 日跑输中间组 156 bps。
EXTREME_QUANTILE: float = 0.9


def compute_mf_strength(
    conn: duckdb.DuckDBPyConnection,
    start_date: str | None = None,
    end_date: str | None = None,
    window: int = DEFAULT_WINDOW,
) -> pd.DataFrame:
    """计算每日每股的主力资金强度。

    Parameters
    ----------
    conn
        已打开的 DuckDB 连接（只读即可）。
    start_date, end_date
        ``YYYY-MM-DD`` 过滤 ``trade_date``；``None`` 表示不限。
    window
        累计窗口（交易日数）。

    Returns
    -------
    DataFrame
        列: ``symbol`` / ``trade_date`` / ``main_net`` / ``amount`` / ``mf_strength``。
        仅含窗口完整（``min_periods=window``）的行；``amount`` 为 0 或空的行被剔除。

    Notes
    -----
    停牌日不补值：``rolling`` 按**已有行**累加，跨停牌会略微拉长真实日历跨度。
    这是市场惯例的近似，但**不要**把它当作严格的「连续 5 个交易日」。
    """
    where = ["t.main_net IS NOT NULL", "k.amount > 0"]
    params: list[object] = []
    if start_date:
        where.append("t.trade_date >= ?")
        params.append(start_date)
    if end_date:
        where.append("t.trade_date <= ?")
        params.append(end_date)

    sql = f"""
        SELECT t.symbol, t.trade_date, t.main_net, k.amount
        FROM fund_flow_daily_tx t
        JOIN daily_kline k
          ON t.symbol = k.symbol AND t.trade_date = k.trade_date
        WHERE {' AND '.join(where)}
        ORDER BY t.symbol, t.trade_date
    """
    df = conn.execute(sql, params).df()
    if df.empty:
        return df.assign(mf_strength=pd.Series(dtype=float))

    grp = df.groupby("symbol", group_keys=False)
    df["_net_sum"] = grp["main_net"].transform(
        lambda s: s.rolling(window, min_periods=window).sum()
    )
    df["_amt_sum"] = grp["amount"].transform(
        lambda s: s.rolling(window, min_periods=window).sum()
    )
    df["mf_strength"] = df["_net_sum"] / df["_amt_sum"]
    df = df.drop(columns=["_net_sum", "_amt_sum"])
    return df.dropna(subset=["mf_strength"]).reset_index(drop=True)


def flag_extreme_inflow(
    df: pd.DataFrame,
    quantile: float = EXTREME_QUANTILE,
    col: str = "mf_strength",
) -> pd.DataFrame:
    """按**日横截面**标记极端主力流入（默认 ≥90 分位）。

    Parameters
    ----------
    df
        ``compute_mf_strength`` 的返回值（须含 ``trade_date`` 与 ``col``）。
    quantile
        分位阈值；0.9 ⇒ 前 10%。
    col
        因子列名。

    Returns
    -------
    DataFrame
        原表追加 ``is_extreme_inflow``（bool）一列。

    Notes
    -----
    阈值**逐日独立**计算，不用全样本分位 —— 否则会用未来信息（前视偏差）。
    """
    if col not in df.columns:
        raise KeyError(f"缺少因子列 {col!r}")
    out = df.copy()
    thr = out.groupby("trade_date")[col].transform(lambda s: s.quantile(quantile))
    out["is_extreme_inflow"] = out[col] >= thr
    return out
