"""
A股选股筛选器：从 Sina 源获取全市场行情，按条件过滤
"""
import logging
import numpy as np
import pandas as pd
from datetime import datetime
from pathlib import Path
from utils import get_cache_ttl

logger = logging.getLogger(__name__)

_CACHE_DIR = Path(__file__).parent.parent / "data_cache"
_CACHE_FILE = _CACHE_DIR / "_screener_cache.csv"
_CACHE_TTL_MINUTES = 5  # 缓存5分钟，避免频繁请求

_INDUSTRY_CACHE_FILE = _CACHE_DIR / "_industry_mapping.csv"
_INDUSTRY_TTL_HOURS = 168  # 行业分类极少变动，缓存7天


def _fetch_spot_data() -> pd.DataFrame:
    """直接从新浪 JSON API 获取全 A 股实时行情（含 PE/PB/市值）"""
    import requests
    from akshare.stock.cons import zh_sina_a_stock_url, zh_sina_a_stock_payload
    from akshare.stock.stock_zh_a_sina import _get_zh_a_page_count

    page_count = _get_zh_a_page_count()

    all_data = []
    for page in range(1, page_count + 1):
        p = zh_sina_a_stock_payload.copy()
        p.update({"page": page})
        try:
            r = requests.get(zh_sina_a_stock_url, params=p, timeout=30)
            page_data = r.json()
            if page_data:
                all_data.extend(page_data)
        except Exception:
            continue

    df = pd.DataFrame(all_data)
    if df.empty:
        return pd.DataFrame()

    # 关键：code 强制字符串 + 补全6位，防止 pandas 类型推断吞掉前导零
    if "code" in df.columns:
        df["code"] = df["code"].astype(str).str.zfill(6)

    # JSON字段→标准列名
    df = df.rename(columns={
        "code": "code", "name": "name",
        "trade": "price", "pricechange": "change", "changepercent": "pct_change",
        "settlement": "prev_close", "open": "open", "high": "high", "low": "low",
        "volume": "volume", "amount": "turnover",
        "per": "pe", "pb": "pb",
        "mktcap": "market_cap",  # 总市值(万元)
        "nmc": "circulating_cap",  # 流通市值(万元)
        "turnoverratio": "turnover_rate",  # 换手率(%)
    })
    # 保留 symbol（如 sh600036）和 code（6位）
    df["code_raw"] = df.get("symbol", df["code"])

    numeric_cols = ["price", "pct_change", "change", "open", "high", "low",
                     "prev_close", "volume", "turnover",
                     "pe", "pb", "market_cap", "circulating_cap", "turnover_rate"]
    for c in numeric_cols:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")

    return df


def _is_cache_fresh() -> bool:
    if not _CACHE_FILE.exists():
        return False
    mtime = datetime.fromtimestamp(_CACHE_FILE.stat().st_mtime)
    return (datetime.now() - mtime).total_seconds() < get_cache_ttl(5, 30) * 60


def get_stock_list(force_refresh: bool = False) -> pd.DataFrame:
    """获取 A 股全市场行情 DataFrame，自动缓存"""
    if not force_refresh and _is_cache_fresh():
        df = pd.read_csv(_CACHE_FILE, dtype={"code": str})
        return df

    df = _fetch_spot_data()
    _CACHE_DIR.mkdir(parents=True, exist_ok=True)
    df.to_csv(_CACHE_FILE, index=False)
    return df


# 申万行业分类代码 → 名称映射（一级行业，前2位代码）
_SW_INDUSTRY_MAP = {
    "11": "农林牧渔",
    "21": "采掘",
    "22": "基础化工",
    "23": "钢铁",
    "24": "有色金属",
    "25": "建筑材料",
    "26": "建筑装饰",
    "27": "电子",
    "28": "汽车",
    "31": "电力设备",
    "32": "计算机",
    "33": "家用电器",
    "34": "食品饮料",
    "35": "纺织服饰",
    "36": "轻工制造",
    "37": "医药生物",
    "41": "公用事业",
    "42": "交通运输",
    "43": "房地产",
    "45": "商贸零售",
    "46": "社会服务",
    "47": "银行",
    "48": "非银金融",
    "49": "综合",
    "51": "传媒",
    "61": "通信",
    "62": "机械设备",
    "63": "电力设备",
    "64": "建筑装饰",
    "65": "国防军工",
    "71": "计算机",
    "72": "传媒",
    "73": "通信",
    "74": "煤炭",
    "75": "石油石化",
    "76": "环保",
    "77": "美容护理",
}

# 二级/三级 细分行业代码 → 名称（满足用户关注的细分板块）
_SW_SUB_INDUSTRY_MAP = {
    "2701": "半导体",
    "2702": "元件",
    "2703": "光学光电子",
    "2704": "其他电子",
    "2705": "消费电子",
    "2706": "电子化学品",
    "3404": "白酒",
    "3405": "食品加工",
    "3406": "饮料乳品",
    "3407": "调味发酵品",
    "3408": "休闲食品",
    "3501": "服装家纺",
    "3502": "饰品",
    "3503": "纺织制造",
    "3601": "造纸",
    "3602": "包装印刷",
    "3603": "家居用品",
    "3604": "文娱用品",
    "3701": "化学制药",
    "3702": "中药",
    "3703": "生物制品",
    "3704": "医疗器械",
    "3705": "医药商业",
    "3706": "医疗服务",
    "4301": "房地产开发",
    "4302": "房地产服务",
    "4501": "一般零售",
    "4502": "专业连锁",
    "4503": "互联网电商",
    "4504": "贸易",
    "4601": "旅游及景区",
    "4602": "酒店餐饮",
    "4603": "教育",
    "4604": "体育",
    "4605": "专业服务",
    "4606": "会展服务",
    "4701": "国有大型银行",
    "4702": "股份制银行",
    "4703": "城商行",
    "4704": "农商行",
    "4801": "证券",
    "4802": "保险",
    "4803": "多元金融",
    "4804": "金融控股",
    "4901": "综合",
    "6501": "航天装备",
    "6502": "航空装备",
    "6503": "地面兵装",
    "6504": "航海装备",
    "6505": "军工电子",
    "6506": "军工材料",
    "2801": "乘用车",
    "2802": "商用车",
    "2803": "汽车零部件",
    "2804": "汽车服务",
    "2805": "摩托车及其他",
    "3301": "白色家电",
    "3302": "黑色家电",
    "3303": "小家电",
    "3304": "家电零部件",
    "2401": "贵金属",
    "2402": "工业金属",
    "2403": "小金属",
    "2404": "能源金属",
    "2201": "化学原料",
    "2202": "化学制品",
    "2203": "化学纤维",
    "2204": "塑料",
    "2205": "橡胶",
    "2206": "农化制品",
    "2207": "非金属材料",
}


def _map_sw_code_to_names(code: str) -> list[str]:
    """将申万6位行业代码转为行业名称列表 [一级名称, 二级名称(如有)]"""
    names = []
    cat1 = code[:2]
    cat2 = code[:4]
    if cat1 in _SW_INDUSTRY_MAP:
        names.append(_SW_INDUSTRY_MAP[cat1])
    if cat2 in _SW_SUB_INDUSTRY_MAP:
        names.append(_SW_SUB_INDUSTRY_MAP[cat2])
    # 三级代码兜底：若一二级均未命中，直接用6位代码作为名称
    if not names:
        names.append(code)
    return names


def _build_industry_mapping() -> dict:
    """从申万行业分类构建 股票代码→行业名称列表 映射（取每只股票最新分类）"""
    import requests
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    _original_send = requests.Session.send

    def _patched_send(self, request, **kwargs):
        kwargs["verify"] = False
        return _original_send(self, request, **kwargs)

    try:
        import akshare as ak
        requests.Session.send = _patched_send
        df = ak.stock_industry_clf_hist_sw()
    except Exception:
        return {}
    finally:
        requests.Session.send = _original_send

    if df.empty:
        return {}

    # 每只股票取最新的一条分类记录
    latest = df.sort_values("update_time").groupby("symbol").last().reset_index()

    code_to_industry: dict[str, list[str]] = {}
    for _, row in latest.iterrows():
        symbol = row["symbol"]
        sw_code = row["industry_code"]
        names = _map_sw_code_to_names(sw_code)
        code_to_industry[symbol] = names

    return code_to_industry


def _load_industry_mapping() -> dict:
    """加载行业映射（24小时缓存，首次自动构建）"""
    if _INDUSTRY_CACHE_FILE.exists():
        age_sec = (datetime.now() - datetime.fromtimestamp(
            _INDUSTRY_CACHE_FILE.stat().st_mtime)).total_seconds()
        if age_sec < _INDUSTRY_TTL_HOURS * 3600:
            df = pd.read_csv(_INDUSTRY_CACHE_FILE, dtype={"code": str, "industry": str})
            if "code" in df.columns and "industry" in df.columns:
                mapping: dict[str, list[str]] = {}
                for _, row in df.iterrows():
                    mapping.setdefault(row["code"], []).append(row["industry"])
                return mapping

    mapping = _build_industry_mapping()
    if mapping:
        rows = [{"code": c, "industry": i}
                for c, inds in mapping.items() for i in inds]
        pd.DataFrame(rows).to_csv(_INDUSTRY_CACHE_FILE, index=False)
    return mapping


def get_industry_list() -> list[str]:
    """返回所有可用的行业板块名称（按拼音排序）"""
    try:
        mapping = _load_industry_mapping()
        industries = sorted({i for inds in mapping.values() for i in inds})
        return industries
    except Exception:
        return []


# ════════════════ 资金流向 & 成交额排行 ════════════════

import time as _time

# 自愈同步节流：同步失败（如同花顺接口被限流）时，避免每次渲染页面都重试全市场抓取
_last_fund_sync_attempt: dict[str, float] = {}
_FUND_SYNC_THROTTLE = 600  # 秒，同一 kline 日期 10 分钟内最多重试一次


def get_fund_flow_data(force_refresh: bool = False) -> pd.DataFrame:
    """资金流向排名 — kline(TDX) × fund_flow(同花顺) 同日期 JOIN

    简化为一条 SQL INNER JOIN，不再做任何"补正"/fallback/merge 的复杂逻辑。
    数据日期 = daily_kline 和 fund_flow_daily 都有数据的最近一天。
    """
    from data.database import (
        get_common_trading_date, get_connection, get_stock_name_map,
        get_fund_flow_latest_date, get_latest_trading_date, invalidate_cache,
    )

    trade_date = get_common_trading_date()

    # ── 自愈：如果资金流明显落后于 kline，触发一次同步（幂等，当日已有则跳过）──
    #    失败后节流：同一 kline 日期 10 分钟内不重复重试，避免每次切页都全市场抓取
    kline_date = get_latest_trading_date()
    flow_date = get_fund_flow_latest_date()
    stale = (
        flow_date is not None and kline_date is not None
        and flow_date < kline_date
    )
    now = _time.monotonic()
    if (trade_date is None or stale) and (now - _last_fund_sync_attempt.get(kline_date, 0.0)) >= _FUND_SYNC_THROTTLE:
        _last_fund_sync_attempt[kline_date] = now
        try:
            from data.fund_flow import sync_fund_flow_snapshot
            sync_fund_flow_snapshot(force=False)
        except Exception as e:
            logger.warning("资金流自愈同步失败（将回退缓存读取）: %s", e)
        # 同步可能写入/更新了数据，清掉 TTL 缓存，重新读取
        invalidate_cache()
        trade_date = get_common_trading_date()  # 同步后再查一次

    if trade_date is None:
        import streamlit as st
        st.session_state["_fund_flow_error"] = "daily_kline 和 fund_flow_daily 没有共同的交易日期，请先同步数据"
        st.session_state["_fund_flow_date"] = None
        return pd.DataFrame(columns=["code", "name", "price", "pct_change",
                                      "main_capital", "capital_inflow",
                                      "capital_outflow", "turnover_rate", "turnover"])

    # 记录数据日期，供 UI 显示
    import streamlit as st
    st.session_state["_fund_flow_date"] = trade_date
    # 若仍落后于 kline，说明同步失败，给出过期提示
    if kline_date and trade_date < kline_date:
        st.session_state["_fund_flow_error"] = (
            f"⚠️ 资金流数据停留在 {trade_date}（kline 最新 {kline_date}），同步失败或非交易日"
        )
    else:
        st.session_state["_fund_flow_error"] = None

    conn = get_connection(read_only=True)
    try:
        # ── 一条 SQL：kline JOIN fund_flow，同一天同一只股票 ──
        df = conn.execute("""
            SELECT
                k.symbol            AS code,
                k.close             AS price,
                COALESCE(k.amount, 0) AS turnover,
                k.volume,
                f.main_net          AS main_capital,
                f.capital_inflow,
                f.capital_outflow,
                f.turnover_rate
            FROM daily_kline k
            INNER JOIN fund_flow_daily f
                ON f.symbol = k.symbol AND f.trade_date = k.trade_date
            WHERE k.trade_date = ?
            ORDER BY f.main_net DESC
        """, [trade_date]).df()

        if df is None or df.empty:
            return pd.DataFrame(columns=["code", "name", "price", "pct_change",
                                          "main_capital", "capital_inflow",
                                          "capital_outflow", "turnover_rate", "turnover"])

        # ── 涨跌幅 = (close - 前日close) / 前日close × 100 ──
        prev_date = conn.execute(
            "SELECT MAX(trade_date) FROM daily_kline WHERE trade_date < ?",
            [trade_date]
        ).fetchone()[0]
        if prev_date:
            prev = conn.execute(
                "SELECT symbol, close FROM daily_kline WHERE trade_date = ?",
                [str(prev_date)]
            ).df()
            if prev is not None and not prev.empty:
                prev["code"] = prev["symbol"].astype(str)
                df = df.merge(prev[["code", "close"]], on="code", how="left",
                              suffixes=("", "_prev"))
                mask = df["close"].notna() & (df["close"] > 0)
                df["pct_change"] = np.nan
                df.loc[mask, "pct_change"] = (
                    (df.loc[mask, "price"] - df.loc[mask, "close"])
                    / df.loc[mask, "close"] * 100
                ).round(2)
                df = df.drop(columns=["close"])
            else:
                df["pct_change"] = np.nan
        else:
            df["pct_change"] = np.nan

        # ── 补齐名称 ──
        names = get_stock_name_map()
        df["name"] = df["code"].map(names).fillna("")

        # ── 最终列顺序 ──
        keep = ["code", "name", "price", "pct_change", "main_capital",
                "capital_inflow", "capital_outflow", "turnover_rate", "turnover"]
        return df[[c for c in keep if c in df.columns]].reset_index(drop=True)

    finally:
        conn.close()


def get_top_turnover(n: int = 50) -> pd.DataFrame:
    """成交额最多的 N 只个股（基于实时行情数据）"""
    df = get_stock_list()
    top = df.nlargest(n, "turnover")
    return top[["code", "name", "price", "pct_change", "turnover"]].reset_index(drop=True)


# ════════════════ 智能选股：多维度数据合并 ════════════════

_COMBINED_CACHE_FILE = _CACHE_DIR / "_combined_cache.csv"
_COMBINED_TTL_MINUTES = 15
_PROFIT_CACHE_FILE = _CACHE_DIR / "_profit_cache.csv"
_PROFIT_TTL_MINUTES = 240  # 财报数据每季度更新，4小时缓存足够


def get_combined_data(force_refresh: bool = False) -> pd.DataFrame:
    """
    合并多维度数据：行情(新浪) + 资金流(同花顺) + 行业(申万)
    返回包含所有维度的宽表 DataFrame
    """
    # 检查缓存：需同时满足 TTL 且依赖的源缓存不超过它
    if not force_refresh and _COMBINED_CACHE_FILE.exists():
        age_sec = (datetime.now() - datetime.fromtimestamp(
            _COMBINED_CACHE_FILE.stat().st_mtime)).total_seconds()
        if age_sec < get_cache_ttl(15, 60) * 60:
            # 确认源数据缓存不新于合并缓存
            combined_mtime = datetime.fromtimestamp(_COMBINED_CACHE_FILE.stat().st_mtime)
            if _CACHE_FILE.exists():
                spot_mtime = datetime.fromtimestamp(_CACHE_FILE.stat().st_mtime)
                if spot_mtime > combined_mtime:
                    pass  # fall through to re-merge
                else:
                    return pd.read_csv(_COMBINED_CACHE_FILE, dtype={"code": str, "industry": str})
            else:
                return pd.read_csv(_COMBINED_CACHE_FILE, dtype={"code": str, "industry": str})

    # 1. 行情数据（含 PE/PB/市值）
    spot = get_stock_list()
    # 统一代码格式：code_raw 已在 _fetch_spot_data 中设置，code 为6位纯数字
    if "code_raw" not in spot.columns:
        spot["code_raw"] = spot["code"]
    spot["code"] = spot["code"].astype(str).str.replace(r"^(sh|sz|bj)", "", regex=True)

    # 2. 资金流数据（turnover_rate 换手率来自新浪行情 spot，不在此覆盖，避免列名冲突）
    try:
        flow = get_fund_flow_data()
        flow_cols = [c for c in ["code", "main_capital", "capital_inflow",
                                  "capital_outflow"] if c in flow.columns]
        flow = flow[flow_cols]
    except Exception:
        flow = pd.DataFrame(columns=["code"])

    # 3. 行业分类
    try:
        mapping = _load_industry_mapping()
        if mapping:
            ind_rows = [{"code": c, "industry": ", ".join(inds)}
                        for c, inds in mapping.items()]
            industry_df = pd.DataFrame(ind_rows)
        else:
            industry_df = pd.DataFrame(columns=["code", "industry"])
    except Exception:
        industry_df = pd.DataFrame(columns=["code", "industry"])

    # 4. 盈利能力数据（最新季度财报）
    try:
        profit = _fetch_profitability_data()
    except Exception:
        profit = pd.DataFrame(columns=_YJBB_OUTPUT_COLUMNS)

    # 合并
    merged = spot.merge(flow, on="code", how="left")
    merged = merged.merge(industry_df, on="code", how="left")
    merged = merged.merge(profit, on="code", how="left")
    merged["industry"] = merged["industry"].fillna("")

    # 填充缺失的资金流数据（turnover_rate 换手率属于行情，不做 0 填充）
    for col in ["main_capital", "capital_inflow", "capital_outflow"]:
        if col in merged.columns:
            merged[col] = merged[col].fillna(0)
        else:
            merged[col] = 0

    # 盈利能力字段填充
    for pcol in ["roe", "profit_growth", "gross_margin"]:
        if pcol in merged.columns:
            merged[pcol] = merged[pcol].fillna(0)
        else:
            merged[pcol] = 0

    # 估值字段来自 Sina，NaN 保留为 NaN（表示无数据）
    for vcol in ["pe", "pb", "market_cap", "circulating_cap", "turnover_rate"]:
        if vcol not in merged.columns:
            merged[vcol] = float("nan")

    # 按上海→深圳→北交所排序，主力资金数据对上海/深圳覆盖更全
    merged["_market_order"] = merged["code"].apply(
        lambda c: 0 if c[:1] == "6" else (1 if c[:1] in "03" else 2)
    )
    merged = merged.sort_values(["_market_order", "code"]).drop(columns=["_market_order"])

    _CACHE_DIR.mkdir(parents=True, exist_ok=True)
    merged.to_csv(_COMBINED_CACHE_FILE, index=False)
    return merged


# ── M11-B：ak.stock_yjbb_em 的「按列名」映射表 ──
# 旧实现用**位置索引**取列（``cols[1]`` / ``cols[8]`` / ``cols[11]`` / ``cols[13]``）。
# 一旦 akshare 增删/重排该接口列布局（本项目历史上已发生过一次 akshare **接口名**
# 漂移，列布局漂移是同级风险），位置索引会**静默取错列**，错值再被
# ``pd.to_numeric(errors="coerce")`` 吞成 NaN、``fillna(0)`` 变成 **0**——不抛异常、
# 不报警，选股结果直接错（与历史「7 张表恒 0 行」的位置耦合属同一族缺陷）。
# 改为按**列名**取值后，列名对不上会走 ``_map_yjbb_columns`` 的「响亮失败」分支。
#
# 列名以 2026-06 实测的 akshare(``stock_yjbb_em(date="20260630")``, 11449 行 × 16 列) 为准：
#   序号 / 股票代码 / 股票简称 / 每股收益 / 营业总收入-营业总收入 /
#   营业总收入-同比增长 / 营业总收入-季度环比增长 / 净利润-净利润 /
#   净利润-同比增长 / 净利润-季度环比增长 / 每股净资产 / 净资产收益率 /
#   每股经营现金流量 / 销售毛利率 / 所处行业 / 最新公告日期
# 必需源列：缺任一 → _map_yjbb_columns「响亮失败」（返回空表，绝不静默回退位置映射/填 0）。
_YJBB_REQUIRED_MAP: dict[str, str] = {
    "股票代码": "code",
    "净资产收益率": "roe",
    "净利润-同比增长": "profit_growth",
    "销售毛利率": "gross_margin",
}

# 可选源列：缺失**不**让整批取数放弃（缺失时该输出列全为 None）。
#
# 「最新公告日期」是 2026-06 实测 16 列中的最后一列（见上文列清单），承载财报披露日
# 这一时序信号，价值高；但它**不参与** roe / profit_growth / gross_margin 这些核心
# 盈利列的计算，缺它不应连累整批取数。故划为**可选**：缺失时只丢这一列（值 None），
# 其余四列照常产出——避免「上游哪天少了一列时序字段，整张盈利能力表直接空掉」。
_YJBB_OPTIONAL_MAP: dict[str, str] = {
    "最新公告日期": "announce_date",
}

# 完整映射表＝必需 ∪ 可选。**仅**用于「按列名取列」；缺失检查只覆盖 _YJBB_REQUIRED_MAP。
_YJBB_FIELD_MAP: dict[str, str] = {**_YJBB_REQUIRED_MAP, **_YJBB_OPTIONAL_MAP}

# 输出契约：列集合与顺序恒为这五列（announce_date 恒在最后）。
_YJBB_OUTPUT_COLUMNS: list[str] = [
    "code", "roe", "profit_growth", "gross_margin", "announce_date",
]


def _map_yjbb_columns(raw: pd.DataFrame) -> pd.DataFrame:
    """按列名把 ``ak.stock_yjbb_em`` 的原始表映射为 :data:`_YJBB_OUTPUT_COLUMNS`。

    与**列位置解耦**：只依据 :data:`_YJBB_FIELD_MAP` 里的列名取列，因此对「列顺序变化」
    与「新增中间列」都免疫。

    **必需列 vs 可选列**：只有 :data:`_YJBB_REQUIRED_MAP` 的源列（股票代码 / 净资产
    收益率 / 净利润-同比增长 / 销售毛利率）缺失才「响亮失败」返回空表；
    :data:`_YJBB_OPTIONAL_MAP` 的源列（``最新公告日期``）缺失时**不**放弃整批——该输出
    列（``announce_date``）填 ``None``，其余四列照常。理由：``announce_date`` 是披露日
    这一时序信号，不参与核心盈利列计算，缺它不应连累整批取数。

    Args:
        raw: ``ak.stock_yjbb_em(date=...)`` 返回的原始 DataFrame。

    Returns:
        规范化后的 DataFrame，列顺序恒为 :data:`_YJBB_OUTPUT_COLUMNS`。其中 ``code`` 经
        ``astype(str).str.strip().str.zfill(6)`` 补足 6 位；``roe`` / ``profit_growth`` /
        ``gross_margin`` 经 ``pd.to_numeric(errors="coerce")`` 后 ``fillna(0)``；
        ``announce_date`` 经 ``pd.to_datetime(errors="coerce").dt.strftime("%Y-%m-%d")``
        归一为 ``YYYY-MM-DD`` **字符串**，``NaT`` → ``None``——**绝不** ``fillna(0)``。

    Raises:
        无。**必需源列缺失时"响亮失败"**：记录 ``logger.warning``（逐一点名缺失列名，
        并附带实际列名清单），随后返回**空 DataFrame**（列仍为 ``_YJBB_OUTPUT_COLUMNS``）——
        **绝不**回退位置映射，**绝不**返回一坨 0。
    """
    missing = [src for src in _YJBB_REQUIRED_MAP if src not in raw.columns]
    if missing:
        logger.warning(
            "ak.stock_yjbb_em 缺少必需列 %s；实际列名=%s；"
            "本次盈利能力取数放弃（返回空表，不静默回退位置映射、不填 0）",
            missing,
            list(raw.columns),
        )
        return pd.DataFrame(columns=_YJBB_OUTPUT_COLUMNS)

    # 可选源列缺失时补一列占位（值 None），使下面按 _YJBB_FIELD_MAP 取列不 KeyError。
    available = raw
    absent_optional = [c for c in _YJBB_OPTIONAL_MAP if c not in raw.columns]
    if absent_optional:
        available = raw.copy()
        for c in absent_optional:
            available[c] = None

    df = available[list(_YJBB_FIELD_MAP)].rename(columns=_YJBB_FIELD_MAP).copy()
    df = df[_YJBB_OUTPUT_COLUMNS]
    df["code"] = df["code"].astype(str).str.strip().str.zfill(6)
    for c in ["roe", "profit_growth", "gross_margin"]:
        df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0)

    # announce_date：归一为 YYYY-MM-DD 字符串；不可解析 / 缺失 → None（绝不 fillna(0)）。
    # 显式用 object dtype 落 Series：pandas 3 的默认 str dtype 会把 None 静默转成 NaN，而
    # None 才是本契约对「无披露日」的表示（NaN 会污染下游判空 / merge）。
    dt = pd.to_datetime(df["announce_date"], errors="coerce")
    df["announce_date"] = pd.Series(
        [None if pd.isna(v) else v for v in dt.dt.strftime("%Y-%m-%d").tolist()],
        index=df.index,
        dtype=object,
    )
    return df


# ── M11-B：DB 分支的「物理列名 → 业务列名」归一化 ──
# 背景：_fetch_profitability_data 是「DB 优先、API 补充」双分支。API 分支经
# _map_yjbb_columns 产出**业务列名**（_YJBB_OUTPUT_COLUMNS：code / roe / profit_growth /
# gross_margin），而 DB 分支 get_profitability_db()（data/database.py，等价
# ``SELECT * FROM stock_profitability``）产出的是**物理列名**（symbol / net_profit_growth /
# ...，且**没有** code）。两条分支列名不一致 ⇒ 调用方按业务列名取值时 KeyError：
# get_combined_data（data/screener.py:490）的 ``merged.merge(profit, on="code")`` 在 profit
# 来自 DB 分支时会抛 ``KeyError: 'code'``（智能选股页链路）。该缺陷长期被掩盖，因为
# stock_profitability 表当前为空，DB 分支从没被走到。
#
# 统一做法：DB 分支返回前用**显式输出列白名单**归一化，使「无论数据来自 DB 还是 API，
# 本函数的输出列集合与顺序逐字相同」。这里能做到**严格相等**（而非像 lhb 那样补占位列），
# 因为 API 分支已声明了五列白名单。
# 同族先例：data/lhb.py 的 _LHB_DB_RENAME / _LHB_OUTPUT_COLUMNS / _normalize_lhb_db_rows。
_ZJBB_DB_RENAME = {"symbol": "code", "net_profit_growth": "profit_growth"}


def _normalize_profit_db_rows(df: pd.DataFrame) -> pd.DataFrame:
    """把 ``get_profitability_db()`` 的**物理列名**结果归一为 ``_YJBB_OUTPUT_COLUMNS`` 契约。

    Args:
        df: ``get_profitability_db()`` 的原始返回（列名形如 ``symbol`` /
            ``net_profit_growth``，且**无** ``code``）。

    Returns:
        列集合与顺序恒为 :data:`_YJBB_OUTPUT_COLUMNS` 的 DataFrame。``code`` 经
        ``astype(str).str.strip().str.zfill(6)`` 补足 6 位——必须与
        ``_map_yjbb_columns`` 的写法**逐字一致**，否则 ``merge(on="code")`` 会因
        ``'1' vs '000001'`` **静默匹配不上**（比崩溃更坏）。三个数值列经
        ``pd.to_numeric(errors="coerce").fillna(0)``，同样对齐 ``_map_yjbb_columns``。
        ``announce_date`` **直接透传**（DB 物理列名即 ``announce_date``，DB 侧定义为
        ``VARCHAR(20)`` 的 ``YYYY-MM-DD``，无需再转换）；若 DB 尚未提供该列，则补一列
        ``None`` 占位，以保持与 API 分支的输出列集合 / 顺序逐字相同。

    空帧（``None`` / ``empty``）原样返回（与 ``_normalize_lhb_db_rows`` 同形）。
    """
    if df is None or df.empty:
        return df
    out = df.rename(columns=_ZJBB_DB_RENAME).copy()
    out["code"] = out["code"].astype(str).str.strip().str.zfill(6)
    for c in ["roe", "profit_growth", "gross_margin"]:
        out[c] = pd.to_numeric(out[c], errors="coerce").fillna(0)
    # announce_date：DB 物理列名即 announce_date，直接透传（不解析、不改格式）；DB 未提供
    # 该列时补 None 占位。仅把缺失值统一成 None（pandas 3 默认 str dtype 会把 None 变 NaN，
    # 显式 object dtype 才不会），以保证与 API 分支的输出列集合 / 顺序逐字相同。
    if "announce_date" not in out.columns:
        out["announce_date"] = None
    out["announce_date"] = pd.Series(
        [None if pd.isna(v) else v for v in out["announce_date"].tolist()],
        index=out.index,
        dtype=object,
    )
    return out[_YJBB_OUTPUT_COLUMNS]


def _fetch_profitability_data(force_refresh: bool = False) -> pd.DataFrame:
    """获取全市场最新季度盈利能力数据（ROE、净利润增长、毛利率）— DB优先，API补充"""
    from data.database import get_profitability_db, is_profitability_fresh, insert_stock_profitability

    # 1) DB 优先（归一化为业务列名后再返回，与 API 分支列集合逐字一致）
    if not force_refresh and is_profitability_fresh(max_age_hours=4):
        cached = get_profitability_db()
        if not cached.empty:
            return _normalize_profit_db_rows(cached)

    import akshare as ak
    import random as _random
    # 取最近季度末日期（Q1=0331, Q2=0630, Q3=0930, Q4=1231）
    today = datetime.now()
    year, month = today.year, today.month
    quarters = [(3, "0331"), (6, "0630"), (9, "0930"), (12, "1231")]
    report_date = None
    for qm, qd in reversed(quarters):
        if month > qm or (month == qm and today.day >= 15):
            report_date = f"{year}{qd}"
            break
    if report_date is None:
        report_date = f"{year - 1}1231"

    # 指数退避重试：3 次，间隔 1s/2s/4s + 随机抖动
    raw = None
    for attempt in range(3):
        try:
            raw = ak.stock_yjbb_em(date=report_date)
            if raw is not None and not raw.empty:
                break
        except Exception:
            if attempt < 2:
                import time as _time
                _time.sleep((2 ** attempt) + _random.uniform(0, 1))
            raw = None

    if raw is None:
        # 回退到上一季度
        for qm, qd in reversed(quarters):
            fallback = f"{year}{qd}"
            if fallback < report_date:
                try:
                    raw = ak.stock_yjbb_em(date=fallback)
                    if raw is not None and not raw.empty:
                        break
                except Exception:
                    raw = None
        if raw is None:
            if _PROFIT_CACHE_FILE.exists():
                return pd.read_csv(_PROFIT_CACHE_FILE, dtype={"code": str})
            return pd.DataFrame(columns=_YJBB_OUTPUT_COLUMNS)

    if raw.empty:
        return pd.DataFrame(columns=_YJBB_OUTPUT_COLUMNS)

    # M11-B：按列名映射（与列顺序/增列解耦）。必需源列缺失时，_map_yjbb_columns 已
    # 记录「响亮」warning 并返回空表——此处直接返回空表，既不写库、也不写 CSV 缓存，
    # 更不静默填 0（旧位置映射会把错列 coerced 成 0，正是本次要根除的缺陷）。
    df = _map_yjbb_columns(raw)
    if df.empty:
        return df

    # 写入 DB（CSV 保留向后兼容）
    try:
        insert_stock_profitability(df)
    except Exception as e:
        logger.warning("写入 stock_profitability 失败: %s", e)

    _CACHE_DIR.mkdir(parents=True, exist_ok=True)
    df.to_csv(_PROFIT_CACHE_FILE, index=False)
    return df


def recent_lhb_symbols(days: int = 30, asof: "date | None" = None) -> set[str]:
    """近 ``days`` 个自然日内上过龙虎榜的股票集合（黑名单）。

    依据 `docs/lhb_event_2026-10-19.md`：上榜后 5 日超额 **-1.37%**、20 日 **-3.80%**，
    6/6 年全负、流动性匹配后仍有 -1.10%。

    :param days: 回看窗口（自然日）；``<=0`` 返回空集
    :param asof: 截止日；None 取库内最新上榜日
    """
    from datetime import date, timedelta

    from data.database import get_connection

    if days is None or days <= 0:
        return set()
    con = get_connection()
    if asof is None:
        row = con.execute("SELECT MAX(trade_date) FROM lhb_daily").fetchone()
        if not row or row[0] is None:
            return set()
        asof = row[0]
    lo = asof - timedelta(days=int(days))
    rows = con.execute(
        "SELECT DISTINCT symbol FROM lhb_daily WHERE trade_date BETWEEN ? AND ?",
        [lo, asof]).fetchall()
    return {r[0] for r in rows}


def high_turnover_mask(df: pd.DataFrame, frac: float | None) -> pd.Series:
    """返回「应剔除」的布尔掩码：换手率处于**当日截面**最高的 ``frac`` 比例。

    依据（`docs/turnover_factor_6y_2026-10-18.md`）：6 年 1259 天全样本，最高换手组的
    5 日超额为 **-26.5bps**（量比口径 -14.4bps），且控制规模/行业/过去 5 日收益后仍成立。

    * ``frac`` 为空或 ``<= 0`` → 全 False（**默认行为不变**）。
    * ``turnover_rate`` 缺失的股票**不剔除**（缺数据不等于高换手）。
    * 有效样本 ``< 100`` 时不判定（避免小池子把整池砍光）。

    :return: 与 ``df`` 同索引的 bool Series，True = 剔除。
    """
    if not frac or frac <= 0 or "turnover_rate" not in df.columns:
        return pd.Series(False, index=df.index, dtype=bool)
    tr = pd.to_numeric(df["turnover_rate"], errors="coerce")
    valid = tr.dropna()
    if len(valid) < 100:
        return pd.Series(False, index=df.index, dtype=bool)
    q = float(valid.quantile(1.0 - float(frac)))
    # 严格大于分位 → 实际比例约等于 frac；NaN 保持 False（不剔除）
    return (tr > q).fillna(False).astype(bool)


def smart_screen(
    df: pd.DataFrame | None = None,
    *,
    # 行情维度
    price_min: float | None = None,
    price_max: float | None = None,
    pct_change_min: float | None = None,
    pct_change_max: float | None = None,
    volume_min: float | None = None,
    turnover_min: float | None = None,
    market: str = "全部",
    # 估值维度
    pe_min: float | None = None,
    pe_max: float | None = None,
    pb_min: float | None = None,
    pb_max: float | None = None,
    mktcap_min: float | None = None,
    mktcap_max: float | None = None,
    turnover_rate_min: float | None = None,
    exclude_high_turnover: float | None = None,
    # 资金维度
    main_capital_min: float | None = None,
    main_capital_max: float | None = None,
    hot_money_min: float | None = None,
    net_flow_pct_min: float | None = None,
    net_flow_pct_max: float | None = None,
    # 行业维度
    industries: list[str] | None = None,
    # 搜索
    keyword: str = "",
    # 排序
    sort_by: str = "",
    ascending: bool = False,
    top_n: int | None = None,
) -> pd.DataFrame:
    """
    智能多维度选股

    参数:
        sort_by: 排序字段 (code, price, pct_change, volume, turnover,
                  main_capital, hot_money, net_flow_pct)
        top_n: 取前 N 只，None 返回全部
    """
    if df is None:
        df = get_combined_data()
    # 高换手剔除：分位必须基于**输入全集**算，所以先剔、再跑其它条件
    # （若放到最后，分位会按已筛选子集重算，含义就变了）。
    if exclude_high_turnover:
        _excl = high_turnover_mask(df, exclude_high_turnover)
        result = df.loc[~_excl.to_numpy()].copy()
    else:
        result = df.copy()

    # 行情筛选
    if market == "上海":
        result = result[result["code"].str.startswith("6")]
    elif market == "深圳":
        result = result[result["code"].str.startswith(("0", "3"))]
    elif market == "北交所":
        result = result[result["code"].str.startswith(("8", "4", "9"))]

    if price_min is not None:
        result = result[result["price"] >= price_min]
    if price_max is not None:
        result = result[result["price"] <= price_max]
    if pct_change_min is not None:
        result = result[result["pct_change"] >= pct_change_min]
    if pct_change_max is not None:
        result = result[result["pct_change"] <= pct_change_max]
    if volume_min is not None:
        result = result[result["volume"] >= volume_min]
    if turnover_min is not None:
        result = result[result["turnover"] >= turnover_min]

    # 估值筛选
    if "pe" in result.columns:
        if pe_min is not None:
            result = result[result["pe"] >= pe_min]
        if pe_max is not None:
            result = result[result["pe"] <= pe_max]
    if "pb" in result.columns:
        if pb_min is not None:
            result = result[result["pb"] >= pb_min]
        if pb_max is not None:
            result = result[result["pb"] <= pb_max]
    if "market_cap" in result.columns:
        if mktcap_min is not None:
            result = result[result["market_cap"] >= mktcap_min]
        if mktcap_max is not None:
            result = result[result["market_cap"] <= mktcap_max]
    if "turnover_rate" in result.columns:
        if turnover_rate_min is not None:
            result = result[result["turnover_rate"] >= turnover_rate_min]

    # 资金流筛选
    if "main_capital" in result.columns:
        if main_capital_min is not None:
            result = result[result["main_capital"] >= main_capital_min]
        if main_capital_max is not None:
            result = result[result["main_capital"] <= main_capital_max]
    if "hot_money" in result.columns and hot_money_min is not None:
        result = result[result["hot_money"] >= hot_money_min]
    if "net_flow_pct" in result.columns:
        if net_flow_pct_min is not None:
            result = result[result["net_flow_pct"] >= net_flow_pct_min]
        if net_flow_pct_max is not None:
            result = result[result["net_flow_pct"] <= net_flow_pct_max]

    # 行业筛选
    if industries:
        result = result[
            result["industry"].apply(
                lambda s: any(ind in str(s).split(", ") for ind in industries)
            )
        ]

    # 关键词搜索
    if keyword:
        kw = keyword.lower()
        mask = result["code"].astype(str).str.contains(kw) | \
               result["name"].astype(str).str.lower().str.contains(kw)
        result = result[mask]

    # 排序
    sort_cols = [
        "price", "pct_change", "volume", "turnover",
        "main_capital", "hot_money", "net_flow_pct",
        "pe", "pb", "market_cap", "turnover_rate",
        "upside_score", "trend_score", "ambush_score",
        "roe", "profit_growth", "gross_margin",
    ]
    if sort_by and sort_by in sort_cols and sort_by in result.columns:
        result = result.sort_values(sort_by, ascending=ascending)
    elif sort_by == "upside_score" and "upside_score" not in result.columns:
        from .factors import compute_upside_score
        result["upside_score"] = compute_upside_score(result)
        result = result.sort_values("upside_score", ascending=False)
    elif sort_by == "trend_score" and "trend_score" not in result.columns:
        from .factors import compute_trend_score
        result["trend_score"] = compute_trend_score(result)
        result = result.sort_values("trend_score", ascending=False)
    elif sort_by == "ambush_score" and "ambush_score" not in result.columns:
        from .factors import compute_ambush_score
        result["ambush_score"] = compute_ambush_score(result)
        result = result.sort_values("ambush_score", ascending=False)

    # 取前N
    if top_n is not None and top_n > 0:
        result = result.head(top_n)

    return result.reset_index(drop=True)
