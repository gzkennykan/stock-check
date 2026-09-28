"""
融资融券数据模块：沪深两市融资融券余额、融资买入、融券卖出
数据源: 上交所/深交所 (AKShare)
"""
import logging
import pandas as pd
from datetime import datetime
from pathlib import Path
from utils import retry

_CACHE_DIR = Path(__file__).parent.parent / "data_cache"
_MARGIN_SSE_CACHE = _CACHE_DIR / "_margin_sse_cache.csv"
_MARGIN_SZSE_CACHE = _CACHE_DIR / "_margin_szse_cache.csv"
_MARGIN_MERGED_CACHE = _CACHE_DIR / "_margin_merged_cache.csv"
_MARGIN_TTL_MINUTES = 30  # 两融数据每日更新一次，缓存30分钟即可


def _is_fresh(path: Path, ttl: int = _MARGIN_TTL_MINUTES) -> bool:
    if not path.exists():
        return False
    age = (datetime.now() - datetime.fromtimestamp(path.stat().st_mtime)).total_seconds()
    return age < ttl * 60


@retry(times=2, delay=1.5)
def _fetch_margin_sse() -> pd.DataFrame:
    """获取上交所融资融券每日汇总数据（AKShare: macro_china_market_margin_sh）。

    返回历史全量日序列（约 2010-03-31 起），单位「元」，接口无参数。
    注意：旧接口名 stock_margin_sse_daily 在当前 akshare(1.18.x) 中已不存在（接口名漂移）。
    """
    import akshare as ak
    try:
        raw = ak.macro_china_market_margin_sh()
    except Exception as e:
        raise RuntimeError(f"上交所两融接口调用失败: {e}")

    if raw is None or raw.empty:
        return pd.DataFrame()

    df = pd.DataFrame()
    # 列名映射（处理可能的列名差异）
    col_map = {
        "信用交易日期": "date", "日期": "date",
        "融资余额": "margin_balance", "融资余额(元)": "margin_balance",
        "融资买入额": "margin_buy", "融资买入额(元)": "margin_buy",
        "融券余量": "short_vol", "融券余量(股)": "short_vol",
        "融券余额": "short_balance", "融券余额(元)": "short_balance",
        "融券卖出量": "short_sell", "融券卖出量(股)": "short_sell",
        "融资偿还额": "margin_repay", "融资偿还额(元)": "margin_repay",
    }

    for cn_name, en_name in col_map.items():
        if cn_name in raw.columns:
            df[en_name] = raw[cn_name]

    # Convert to standard format
    if "date" in df.columns:
        df["date"] = pd.to_datetime(df["date"], errors="coerce")
        df = df.dropna(subset=["date"])
        df = df.set_index("date").sort_index()

    # Ensure numeric
    for col in df.columns:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    df["exchange"] = "上交所"
    return df


@retry(times=2, delay=1.5)
def _fetch_margin_szse() -> pd.DataFrame:
    """获取深交所融资融券每日汇总数据（AKShare: macro_china_market_margin_sz）。

    返回历史全量日序列（约 2010-03-31 起），单位「元」，接口无参数。
    注意：旧接口名 stock_margin_szse_daily 在当前 akshare(1.18.x) 中已不存在（接口名漂移）；
    近年「融券卖出量 / 融券余量」可能为 NaN → 允许写 NULL。
    """
    import akshare as ak
    try:
        raw = ak.macro_china_market_margin_sz()
    except Exception as e:
        raise RuntimeError(f"深交所两融接口调用失败: {e}")

    if raw is None or raw.empty:
        return pd.DataFrame()

    df = pd.DataFrame()
    col_map = {
        "信用交易日期": "date", "日期": "date",
        "融资余额": "margin_balance", "融资余额(元)": "margin_balance",
        "融资买入额": "margin_buy", "融资买入额(元)": "margin_buy",
        "融券余量": "short_vol", "融券余量(股)": "short_vol",
        "融券余额": "short_balance", "融券余额(元)": "short_balance",
        "融券卖出量": "short_sell", "融券卖出量(股)": "short_sell",
        "融资偿还额": "margin_repay", "融资偿还额(元)": "margin_repay",
    }

    for cn_name, en_name in col_map.items():
        if cn_name in raw.columns:
            df[en_name] = raw[cn_name]

    if "date" in df.columns:
        df["date"] = pd.to_datetime(df["date"], errors="coerce")
        df = df.dropna(subset=["date"])
        df = df.set_index("date").sort_index()

    for col in df.columns:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    df["exchange"] = "深交所"
    return df


def _db_rows_to_display(db_df: pd.DataFrame) -> pd.DataFrame:
    """把 DB 原始行（trade_date / market / *_balance 等，单位「元」）还原成
    ``get_margin_market`` 的**对外口径**：以 trade_date 为索引并补齐 ``*_yi``（亿）列。

    否则走缓存分支时，``get_margin_summary``（读 ``*_yi``）与 ``tab12_northbound``
    会因缺 ``*_yi`` 列而显示 0 / 空图——本函数保证缓存分支与 API 分支同形。
    """
    out = db_df.copy()
    out["trade_date"] = pd.to_datetime(out["trade_date"])
    out = out.sort_values("trade_date").set_index("trade_date")
    for col in ("margin_balance", "margin_buy", "short_balance"):
        if col in out.columns:
            out[f"{col}_yi"] = out[col] / 1e8
    return out


def get_margin_market(force_refresh: bool = False) -> pd.DataFrame:
    """
    获取沪深两市合并的两融汇总数据（按日）— DB优先，API补充。
    返回 DataFrame: date索引, margin_balance(亿), margin_buy(亿),
                    short_balance(亿), short_sell(亿股), net_margin(亿)
    """
    from data.database import get_margin_data_db, insert_margin_data, is_margin_cached
    from datetime import date as dt_date

    # 1) DB 优先（检查当天是否有数据）
    today_str = dt_date.today().isoformat()
    if not force_refresh and is_margin_cached(today_str):
        cached = get_margin_data_db(n_days=200)
        if not cached.empty:
            return _db_rows_to_display(cached)

    # 2) API
    try:
        sse = _fetch_margin_sse()
    except Exception:
        sse = pd.DataFrame()
    try:
        szse = _fetch_margin_szse()
    except Exception:
        szse = pd.DataFrame()

    pieces = []
    for df in [sse, szse]:
        if not df.empty:
            pieces.append(df)

    if not pieces:
        cached = get_margin_data_db(n_days=200)
        if not cached.empty:
            return _db_rows_to_display(cached)
        return pd.DataFrame()

    all_dates = pd.DatetimeIndex([])
    for p in pieces:
        all_dates = all_dates.union(p.index)

    result = pd.DataFrame(index=all_dates.sort_values())
    agg_cols = ["margin_balance", "margin_buy", "margin_repay",
                "short_balance", "short_vol", "short_sell"]

    for col in agg_cols:
        series_list = [p[col] for p in pieces if col in p.columns]
        if series_list:
            combined = pd.concat(series_list, axis=1).sum(axis=1, min_count=1)
            result[col] = combined

    for col in ["margin_balance", "margin_buy", "margin_repay", "short_balance"]:
        if col in result.columns:
            result[f"{col}_yi"] = result[col] / 1e8

    if "short_vol" in result.columns:
        result["short_vol_yi"] = result["short_vol"] / 1e8

    if "margin_buy" in result.columns and "margin_repay" in result.columns:
        result["net_margin_buy"] = result["margin_buy"] - result["margin_repay"]
        result["net_margin_buy_yi"] = result["net_margin_buy"] / 1e8

    result = result.dropna(how="all")

    # 3) 写入 DB —— 显式构造只含表内业务列的 DataFrame（对齐 result 的日期索引，避免赋值错位）
    #    旧写法 result.reset_index().rename(columns={"index": "trade_date"}) 有两处错：
    #    ① 索引名是 "date" 而非 "index" → rename 未生效（列名仍是 date）；
    #    ② 把 *_yi / net_margin_buy* 等表里没有的列也一并传入。
    try:
        db_df = pd.DataFrame(index=result.index)
        db_df["trade_date"] = result.index
        db_df["market"] = "merged"
        for col in ("margin_balance", "margin_buy", "short_balance", "short_sell"):
            db_df[col] = result[col] if col in result.columns else float("nan")
        # 两个 macro 接口均无「融资偿还额」→ 净融资买入不可得 → 如实置 NULL，勿用其它列凑算。
        db_df["net_margin"] = None
        insert_margin_data(db_df)
    except Exception as e:                      # 不再静默吞错（本次教训：表空却无人感知）
        logging.warning("两融数据写库失败: %s", e)

    return result


def get_margin_summary(force_refresh: bool = False) -> dict:
    """获取最新两融市场摘要"""
    df = get_margin_market(force_refresh)
    if df.empty:
        return {}

    latest = df.iloc[-1]
    prev = df.iloc[-2] if len(df) >= 2 else None

    summary = {
        "date": latest.name.strftime("%Y-%m-%d") if hasattr(latest.name, "strftime") else str(latest.name),
        "margin_balance": latest.get("margin_balance_yi", 0),      # 融资余额(亿)
        "margin_buy": latest.get("margin_buy_yi", 0),              # 融资买入额(亿)
        "net_margin_buy": latest.get("net_margin_buy_yi", 0),      # 融资净买入(亿)
        "short_balance": latest.get("short_balance_yi", 0),        # 融券余额(亿)
    }

    if prev is not None:
        summary["margin_balance_change"] = summary["margin_balance"] - prev.get("margin_balance_yi", 0)
        summary["net_buy_change"] = summary["net_margin_buy"] - prev.get("net_margin_buy_yi", 0)
        summary["short_balance_change"] = summary["short_balance"] - prev.get("short_balance_yi", 0)

    # 最近20日均值
    recent = df.tail(20)
    summary["margin_balance_ma20"] = recent["margin_balance_yi"].mean() if "margin_balance_yi" in recent.columns else 0
    summary["margin_buy_ma5"] = recent["margin_buy_yi"].tail(5).mean() if "margin_buy_yi" in recent.columns else 0

    return summary


def get_margin_trend(days: int = 60, force_refresh: bool = False) -> pd.DataFrame:
    """获取最近N日两融趋势数据（用于绘图）"""
    df = get_margin_market(force_refresh)
    if df.empty:
        return df
    return df.tail(days)
