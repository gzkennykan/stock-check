"""
财务数据模块：基本面指标获取（ROE、营收增速、毛利率、负债率等）
数据源: 新浪财经 stock_financial_abstract（覆盖银行/非银全行业）
"""
import logging
import pandas as pd
from pathlib import Path

logger = logging.getLogger(__name__)

_CACHE_DIR = Path(__file__).parent.parent / "data_cache"


# 新浪财经指标名 → 内部字段名
INDICATOR_MAP = {
    "净资产收益率(ROE)": "roe",
    "总资产报酬率(ROA)": "roa",
    "毛利率": "gross_margin",
    "销售净利率": "net_margin",
    "营业总收入增长率": "revenue_yoy",
    "归属母公司净利润增长率": "profit_yoy",
    "资产负债率": "debt_ratio",
    "流动比率": "current_ratio",
    "速动比率": "quick_ratio",
    "基本每股收益": "eps",
    "每股净资产": "bps",
    "营业总收入": "total_revenue",
    "净利润": "net_profit",
    "经营现金流量净额": "operating_cf",
}


def _parse_sina_abstract(df: pd.DataFrame, symbol: str) -> dict | None:
    """解析新浪财经 stock_financial_abstract 返回的宽表。

    🔴 单一报告期锚定（PIT 正确性，任务 ①-2）
    ----------------------------------------
    所有指标**只在最新报告期列（anchor = max(date_cols)）**取值：该列为 NaN / 无该指标行
    则该指标**不写入**（返回 dict 即缺该键），**禁止回退**到更早的报告期。

    为什么必须锚定：旧实现「逐指标各取自己最近的非 NaN 日期」，会把不同季度混进同一行
    （实测 150 只里 5 只 / 3.6% 跨季度混用，如 000016 的 ``roe`` 本应缺失却回溯了 9 个月、
    000013 甚至回溯到 2000-12-31）；而 ``report_period = max(date_cols)`` 与各指标真实
    来源**不同源**，写出来的报告期是错的。锚定后二者严格同源。
    """
    try:
        result = {"symbol": symbol}

        # 日期列：第 3 列往后都是报告期（YYYYMMDD 格式，8 位定长）
        date_cols = [c for c in df.columns[2:] if str(c).isdigit() and len(str(c)) == 8]
        if not date_cols:
            return None

        # 最新报告期列即锚点（8 位定长字符串，字典序 = 时间序）
        anchor = max(date_cols)

        # 同名指标在多个「选项」分类下重复时**首次出现优先**：只认「首个在 anchor 列
        # 有非空值的行」，避免后出现的分类覆盖前面的（如 常用指标 vs 盈利能力 的
        # ``净资产收益率(ROE)``）。前一行在 anchor 为 NaN 时不占位，故不会过度塌陷。
        indicator_values: dict[str, float] = {}
        for _, row in df.iterrows():
            indicator = str(row.iloc[1])
            if indicator not in INDICATOR_MAP or indicator in indicator_values:
                continue
            raw = row[anchor]
            try:
                v = float(raw) if pd.notna(raw) else None
            except (ValueError, TypeError):
                v = None
            if v is not None:
                indicator_values[indicator] = v

        # 仅当 anchor 列有值才写入；缺失即缺键（禁止跨期回退）
        for indicator, en_name in INDICATOR_MAP.items():
            v = indicator_values.get(indicator)
            if v is not None:
                result[en_name] = v

        # 规模指标（元）：新浪返回即绝对数（元），统一为 float
        for key in ["total_revenue", "net_profit", "operating_cf"]:
            if key in result:
                result[key] = float(result[key])

        # 报告期与各指标**同源**：就是锚点 anchor（格式与库内 748 行一致：带横线）
        result["report_period"] = f"{anchor[:4]}-{anchor[4:6]}-{anchor[6:]}"

        return result
    except Exception as e:
        # 保留「兜底不抛」语义，但不再静默吞错：打印可诊断告警（原裸 except 掩盖一切）。
        logger.warning("解析新浪财务摘要失败 symbol=%s: %s", symbol, e)
        return None


# 报告期 MM-DD → 巨潮「预约披露」period 名后缀
_DISCLOSURE_PERIOD_SUFFIX = {
    "03-31": "一季",
    "06-30": "半年报",
    "09-30": "三季",
    "12-31": "年报",
}

# 巨潮「预约披露」整市场表按 period 缓存：一次拉 ~5500 行，供该报告期内全部个股复用，
# 避免逐只调用（748 只逐只 = 748 次整市请求）。失败**不写缓存**，允许后续重试。
_DISCLOSURE_CACHE: dict[str, "pd.DataFrame | None"] = {}


def _load_disclosure(period_key: str) -> "pd.DataFrame | None":
    """取巨潮「预约披露」整市场表（best-effort：失败返回 None，不抛）。"""
    if period_key in _DISCLOSURE_CACHE:
        return _DISCLOSURE_CACHE[period_key]
    try:
        import akshare as ak
        df = ak.stock_report_disclosure(market="沪深京", period=period_key)
    except Exception as e:
        logger.warning("获取巨潮披露日失败 period=%s: %s", period_key, e)
        return None                     # 失败不缓存 → 后续调用可重试
    _DISCLOSURE_CACHE[period_key] = df
    return df


def _resolve_announce_date(symbol: str, report_period: str) -> str | None:
    """把报告期 ``'2026-06-30'`` 解析为**实际披露日** ``'YYYY-MM-DD'``（PIT）。

    数据源：巨潮「预约披露」``ak.stock_report_disclosure``（``实际披露`` 列）。
    报告期 → period key：``0331→{y}一季``、``0630→{y}半年报``、``0930→{y}三季``、
    ``1231→{y}年报``。

    🔴 best-effort：查不到 / 任何异常 → ``None`` + ``logger.warning``，**绝不 raise**，
    绝不打断取数主流程。
    """
    try:
        rp = str(report_period or "")
        if len(rp) != 10:
            return None
        suffix = _DISCLOSURE_PERIOD_SUFFIX.get(rp[5:])
        if suffix is None:
            return None
        df = _load_disclosure(f"{rp[:4]}{suffix}")
        if df is None or df.empty or "股票代码" not in df.columns:
            return None
        code = str(symbol).strip().zfill(6)
        hit = df[df["股票代码"].astype(str).str.zfill(6) == code]
        if hit.empty:
            return None
        val = hit.iloc[0]["实际披露"]
        if val is None or pd.isna(val):
            return None
        return pd.to_datetime(val).strftime("%Y-%m-%d")
    except Exception as e:
        logger.warning("解析披露日失败 symbol=%s report_period=%s: %s",
                       symbol, report_period, e)
        return None


def fetch_financial_indicators(symbol: str) -> dict | None:
    """
    获取单只股票的最新财务指标 — DB优先，API补充。
    新浪财经数据源，银行/非银全行业覆盖。
    """
    from data.database import get_latest_financial, insert_financial_data

    # 1) DB 优先
    cached = get_latest_financial(symbol)
    if cached:
        return cached

    # 2) API
    import akshare as ak
    try:
        df = ak.stock_financial_abstract(symbol=symbol)
        if df.empty or df.shape[1] < 3:
            return None

        result = _parse_sina_abstract(df, symbol)
        if result is None:
            return None

        # 实际披露日（PIT）：best-effort —— 解析到才写入该键（缺失时留 NULL，
        # 随 insert_financial_data 的显式列写入自然落为空）。
        announce = _resolve_announce_date(symbol, result.get("report_period"))
        if announce:
            result["announce_date"] = announce

        # 3) 写入 DB（下次秒级返回）
        try:
            db_df = pd.DataFrame([result])
            insert_financial_data(db_df)
        except Exception as e:
            logger.warning("写入 financial_data 失败 symbol=%s: %s", symbol, e)

        # 股票名称
        try:
            from data.screener import get_stock_list
            stocks = get_stock_list()
            match = stocks[stocks["code"] == symbol]
            if not match.empty:
                result["name"] = str(match.iloc[0]["name"])
        except Exception as e:
            logger.warning("补充股票名称失败 symbol=%s: %s", symbol, e)

        return result
    except Exception:
        return None


def fetch_multi_financials(symbols: list[str]) -> pd.DataFrame:
    """
    批量获取多只股票的财务指标，返回 DataFrame。
    """
    rows = []
    for sym in symbols:
        data = fetch_financial_indicators(sym)
        if data:
            rows.append(data)
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows)


def fetch_performance_forecast(report_date: str = None) -> pd.DataFrame:
    """
    获取 A 股业绩预告数据（东方财富 datacenter 源，缓存兜底）。

    参数:
        report_date: 报告期，如 "2024-12-31"，默认最新
    """
    import time as _time
    import random as _random
    from datetime import datetime
    from utils import resilient_get, resilient_session
    try:
        if report_date is None:
            now = datetime.now()
            y = now.year
            m = now.month
            q = ((m - 1) // 3)
            y = y - 1 if q == 0 else y
            q = 4 if q == 0 else q
            month = q * 3
            day = 31 if month in (3, 12) else 30
            report_date = f"{y}-{month:02d}-{day:02d}"

        url = "https://datacenter.eastmoney.com/securities/api/data/v1/get"
        all_records = []
        page = 1
        session = resilient_session()
        while True:
            params = {
                "sortColumns": "NOTICE_DATE,SECURITY_CODE",
                "sortTypes": "-1,-1",
                "pageSize": "200",
                "pageNumber": str(page),
                "reportName": "RPT_PUBLIC_OP_NEWPREDICT",
                "columns": "ALL",
                "filter": f"(REPORT_DATE='{report_date}')",
            }
            r = resilient_get(url, params=params, timeout=60, session=session)
            data = r.json()
            if not data.get("success"):
                break
            result = data["result"]
            if result is None:
                break
            records = result.get("data") or []
            all_records.extend(records)
            if page >= (result.get("pages") or 1):
                break
            page += 1
            _time.sleep(_random.uniform(0.3, 0.8))

        if not all_records:
            return _load_forecast_cache()

        df = pd.DataFrame(all_records)
        result = pd.DataFrame()
        result["股票代码"] = df["SECURITY_CODE"].astype(str)
        result["股票简称"] = df["SECURITY_NAME_ABBR"].astype(str)
        result["公告日期"] = pd.to_datetime(df["NOTICE_DATE"]).dt.date
        result["报告期"] = pd.to_datetime(df["REPORT_DATE"]).dt.date
        result["预测指标"] = df["PREDICT_FINANCE"].astype(str)
        result["业绩变动"] = df["PREDICT_TYPE"].astype(str)
        result["业绩变动幅度(%)"] = pd.to_numeric(df.get("PREDICT_RATIO_LOWER", 0), errors="coerce")
        result["预测净利润下限"] = pd.to_numeric(df.get("PREDICT_AMT_LOWER", 0), errors="coerce")
        result["预测净利润上限"] = pd.to_numeric(df.get("PREDICT_AMT_UPPER", 0), errors="coerce")
        result["上年同期值"] = pd.to_numeric(df.get("PREYEAR_SAME_PERIOD", 0), errors="coerce")
        result["业绩变动原因"] = df.get("CHANGE_REASON_EXPLAIN", "")

        _CACHE_DIR.mkdir(parents=True, exist_ok=True)
        result.to_csv(_CACHE_DIR / "forecast_cache.csv", index=False)
        return result
    except Exception:
        return _load_forecast_cache()


def _load_forecast_cache() -> pd.DataFrame:
    """加载业绩预告缓存数据"""
    cache_file = _CACHE_DIR / "forecast_cache.csv"
    if cache_file.exists():
        return pd.read_csv(cache_file)
    return pd.DataFrame()
