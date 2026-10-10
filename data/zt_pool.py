"""
涨停板数据模块：东方财富涨停板池 + 强势股 + 炸板监控
数据源: 东方财富 (AKShare)
"""
import logging
import pandas as pd
from datetime import datetime
from pathlib import Path
from utils import retry

logger = logging.getLogger(__name__)

_CACHE_DIR = Path(__file__).parent.parent / "data_cache"
_ZT_CACHE_FILE = _CACHE_DIR / "_zt_pool_cache.csv"
_ZT_STRONG_CACHE = _CACHE_DIR / "_zt_strong_cache.csv"
_ZT_BROKEN_CACHE = _CACHE_DIR / "_zt_broken_cache.csv"
_ZT_PREV_CACHE = _CACHE_DIR / "_zt_prev_cache.csv"
_ZT_TTL_MINUTES = 5


def _today_str() -> str:
    return datetime.now().strftime("%Y%m%d")


def _is_cache_fresh(cache_path: Path, ttl_minutes: int = _ZT_TTL_MINUTES) -> bool:
    if not cache_path.exists():
        return False
    age = (datetime.now() - datetime.fromtimestamp(cache_path.stat().st_mtime)).total_seconds()
    return age < ttl_minutes * 60


@retry(times=2, delay=1.0)
def _fetch_zt_pool(date: str) -> pd.DataFrame:
    """获取当日涨停板池"""
    import akshare as ak
    try:
        raw = ak.stock_zt_pool_em(date=date)
    except Exception as e:
        raise RuntimeError(f"涨停板池接口调用失败: {e}")

    if raw is None or raw.empty:
        return pd.DataFrame()

    df = pd.DataFrame()
    df["code"] = raw.get("代码", raw.iloc[:, 0] if raw.shape[1] > 0 else pd.Series(dtype=str)).astype(str).str.strip()
    df["name"] = raw.get("名称", raw.iloc[:, 1] if raw.shape[1] > 1 else pd.Series(dtype=str)).astype(str).str.strip()

    # 处理可能的列名差异
    col_map = {
        "涨跌幅": "pct_change",
        "最新价": "price",
        "封板资金": "seal_fund",       # AKShare 实际返回的列名
        "封单资金": "seal_fund",       # 兼容旧版本 AKShare
        "封单金额": "seal_fund",
        "换手率": "turnover_rate",
        "流通市值": "float_mktcap",
        "最后封板时间": "zt_time",
        "首次封板时间": "first_zt_time",
        "涨停时间": "zt_time",         # 兼容旧版本
        "首次涨停时间": "first_zt_time",
        "炸板次数": "break_count",
        "所属行业": "industry",
        "成交额": "turnover",
        "连板数": "consecutive_days",  # stock_zt_pool_em 的连板数（逐列实测）
    }

    for cn_name, en_name in col_map.items():
        if cn_name in raw.columns:
            df[en_name] = raw[cn_name]
        elif en_name not in df.columns:
            df[en_name] = pd.NA

    # 数值转换
    for col in ["pct_change", "price", "limit_price", "turnover_rate", "float_mktcap"]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    # 封单资金可能带"亿"/"万"单位
    if "seal_fund" in df.columns:
        df["seal_fund_raw"] = df["seal_fund"].astype(str)
        df["seal_fund_val"] = _parse_seal_fund(df["seal_fund_raw"])

    if "break_count" in df.columns:
        df["break_count"] = pd.to_numeric(df["break_count"], errors="coerce").fillna(0).astype(int)

    # 连板数（上游 stock_zt_pool_em 的「连板数」列）→ consecutive_days
    if "consecutive_days" in df.columns:
        df["consecutive_days"] = pd.to_numeric(
            df["consecutive_days"], errors="coerce").fillna(1).astype(int)

    if "turnover" in df.columns:
        df["turnover"] = pd.to_numeric(df["turnover"], errors="coerce")

    return df


def _parse_seal_fund(series: pd.Series) -> pd.Series:
    """解析封单资金字符串，如 '1.23亿' '4567万' → 万元"""
    import numpy as np

    def _parse_one(v):
        if pd.isna(v):
            return np.nan
        s = str(v).strip()
        if not s:
            return np.nan
        try:
            if "亿" in s:
                return float(s.replace("亿", "")) * 10000
            elif "万" in s:
                return float(s.replace("万", ""))
            else:
                return float(s) / 10000  # 假设原始是元，转万元
        except (ValueError, TypeError):
            return np.nan

    return series.apply(_parse_one)


@retry(times=2, delay=1.0)
def _fetch_zt_strong() -> pd.DataFrame:
    """获取强势股池（连续涨停）"""
    import akshare as ak
    try:
        raw = ak.stock_zt_pool_strong_em()
    except Exception:
        return pd.DataFrame()

    if raw is None or raw.empty:
        return pd.DataFrame()

    df = pd.DataFrame()
    df["code"] = raw.get("代码", raw.iloc[:, 0] if raw.shape[1] > 0 else pd.Series(dtype=str)).astype(str).str.strip()
    df["name"] = raw.get("名称", raw.iloc[:, 1] if raw.shape[1] > 1 else pd.Series(dtype=str)).astype(str).str.strip()

    for cn_name, en_name in [
        ("涨跌幅", "pct_change"), ("最新价", "price"),
        ("涨停价", "limit_price"), ("换手率", "turnover_rate"),
        ("流通市值", "float_mktcap"), ("所属行业", "industry"),
        ("涨停统计", "board_stat"),     # 如 "2/2" 表示2天2板
        ("封板资金", "seal_fund"),
        ("封单资金", "seal_fund"),      # 兼容
    ]:
        if cn_name in raw.columns:
            df[en_name] = raw[cn_name]

    for col in ["pct_change", "price", "turnover_rate"]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    # 从 "涨停统计" 列解析连板天数，如 "2/2" → 2
    if "board_stat" in df.columns:
        df["consecutive_days"] = df["board_stat"].astype(str).str.extract(
            r'(\d+)').iloc[:, 0]
        df["consecutive_days"] = pd.to_numeric(
            df["consecutive_days"], errors="coerce").fillna(1).astype(int)

    if "seal_fund" in df.columns:
        df["seal_fund_val"] = _parse_seal_fund(df["seal_fund"].astype(str))

    return df


@retry(times=2, delay=1.0)
def _fetch_zt_broken() -> pd.DataFrame:
    """获取炸板股池（涨停后打开的股票）"""
    import akshare as ak
    try:
        raw = ak.stock_zt_pool_zbgc_em()
    except Exception:
        return pd.DataFrame()

    if raw is None or raw.empty:
        return pd.DataFrame()

    df = pd.DataFrame()
    df["code"] = raw.get("代码", raw.iloc[:, 0] if raw.shape[1] > 0 else pd.Series(dtype=str)).astype(str).str.strip()
    df["name"] = raw.get("名称", raw.iloc[:, 1] if raw.shape[1] > 1 else pd.Series(dtype=str)).astype(str).str.strip()

    for cn_name, en_name in [
        ("涨跌幅", "pct_change"), ("最新价", "price"),
        ("涨停价", "limit_price"), ("换手率", "turnover_rate"),
        ("所属行业", "industry"), ("炸板次数", "break_count"),
        ("成交额", "turnover"),
    ]:
        if cn_name in raw.columns:
            df[en_name] = raw[cn_name]

    for col in ["pct_change", "price", "turnover_rate"]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    if "break_count" in df.columns:
        df["break_count"] = pd.to_numeric(df["break_count"], errors="coerce").fillna(0).astype(int)

    return df


@retry(times=2, delay=1.0)
def _fetch_zt_previous(date: str) -> pd.DataFrame:
    """获取昨日涨停股今日表现"""
    import akshare as ak
    try:
        raw = ak.stock_zt_pool_previous_em(date=date)
    except Exception:
        return pd.DataFrame()

    if raw is None or raw.empty:
        return pd.DataFrame()

    df = pd.DataFrame()
    df["code"] = raw.get("代码", raw.iloc[:, 0] if raw.shape[1] > 0 else pd.Series(dtype=str)).astype(str).str.strip()
    df["name"] = raw.get("名称", raw.iloc[:, 1] if raw.shape[1] > 1 else pd.Series(dtype=str)).astype(str).str.strip()

    for cn_name, en_name in [
        ("涨跌幅", "pct_change"), ("最新价", "price"),
        ("昨涨停价", "prev_zt_price"), ("所属行业", "industry"),
        ("换手率", "turnover_rate"),
        ("昨日连板数", "consecutive_days"),   # stock_zt_pool_previous_em 的连板数（逐列实测）
    ]:
        if cn_name in raw.columns:
            df[en_name] = raw[cn_name]

    for col in ["pct_change", "price", "turnover_rate"]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    if "consecutive_days" in df.columns:
        df["consecutive_days"] = pd.to_numeric(
            df["consecutive_days"], errors="coerce").fillna(1).astype(int)

    return df


# ════════════════ DB → 业务列名 契约 ════════════════
# 🔴 get_zt_pool_db()（data/database.py:2527，SELECT * FROM zt_pool_daily）返回的是
#    zt_pool_daily 的**物理列名**（symbol / trade_date / pool_type / updated_at），
#    而四个 getter 的 API 分支（_fetch_zt_pool / _fetch_zt_strong / _fetch_zt_broken /
#    _fetch_zt_previous）产出的是**业务列名**（code / date，**无** symbol）。
#    两条分支列名口径不一致 ⇒ 调用方按业务列名取值即 KeyError：
#    tabs/tab9_lhb.py:226 `zt_display["code"]`（搜索分支，无 `col in df.columns` 保护）
#    命中 DB 分支就崩。该缺陷长期被掩盖：当日 zt_pool_daily 无行时只走 API 分支，
#    一旦当日记录落库（新鲜度 lag=0），第二次调用 DB 分支首次命中即炸。
#
#    统一做法：DB 分支返回前用本函数归一为业务列名，使「无论数据来自 DB 还是 API，
#    对外列名口径一致」。同族先例：data/lhb.py:208-254（_LHB_DB_RENAME /
#    _normalize_lhb_db_rows）。
#
# 🔴 契约强度是**包含式**而非严格相等：四个 getter 的 API 分支列集合互不相同
#    （_fetch_zt_strong 有 board_stat、_fetch_zt_broken 有 turnover、
#    _fetch_zt_previous 有 prev_zt_price/query_date；_fetch_zt_pool 的 col_map 又会给
#    每个映射键补 pd.NA，列集合很宽）。强行要求 DB 分支凑齐所有 API 列会逼出「凭空造值」，
#    禁止。故守卫（tests/test_zt_pool_db_contract.py）只断言：
#      (a) code ∈ cols 且 date ∈ cols；
#      (b) symbol/trade_date/pool_type/updated_at ∉ cols（物理列不外泄）；
#      (c) DB 分支列集合 ⊆ 对应 API 分支列集合；
#      (d) UI 真正读取的列（tab9_lhb.py:226/227 无保护直接取值的 code / name）必须存在。
_ZT_DB_RENAME = {"symbol": "code", "trade_date": "date"}
# API 分支没有、仅属 DB 载体的元数据列 —— 必须剥掉，否则 (b) 契约破裂。
_ZT_DB_DROP = ("pool_type", "updated_at")


def _normalize_zt_db_rows(df: pd.DataFrame) -> pd.DataFrame:
    """把 ``get_zt_pool_db()`` 的**物理列名**结果归一为业务列名，并剥掉 DB-only 元数据列。

    * ``symbol → code``、``trade_date → date``，``date`` 归一为 ``'YYYYMMDD'`` **字符串**
      （对齐 API 分支：那边 ``date`` 来自 ``_today_str()``，是 'YYYYMMDD' 字符串）；
    * 丢弃 ``pool_type`` / ``updated_at``（API 分支没有这两列）；
    * 空 frame 原样返回（与 ``data/lhb.py`` 同形）。

    🔴 ``seal_fund_val`` 的推导依据：``insert_zt_pool``（``data/database.py:2499``）经
    ``_explicit_insert``（:2203）按「df 列 ∩ 表列」写入，落库的是 API 原始列 ``seal_fund``
    （``_fetch_zt_pool`` 里 ``df["seal_fund"] = raw[封板资金]``，且 :74 的数值转换循环
    **不含** seal_fund）；而 ``seal_fund_val`` 不是 ``zt_pool_daily`` 的表列
    （DDL 见 ``data/database.py:470-487``），**从不落库**。因此 DB 的 ``seal_fund`` 恒等于
    API 分支的同名字段。API 分支的 ``seal_fund_val = _parse_seal_fund(seal_fund.astype(str))``
    （见 :81 / :159），故这里**重放同一个解析**即可逐字复现 API 分支的 ``seal_fund_val``
    （万元）——既不造值，也不引入单位偏差。
    """
    if df is None or df.empty:
        return df
    out = df.rename(columns=_ZT_DB_RENAME).copy()
    to_drop = [c for c in _ZT_DB_DROP if c in out.columns]
    if to_drop:
        out = out.drop(columns=to_drop)
    # date 归一到 API 分支口径：'YYYYMMDD' 字符串（DB 的 trade_date 是 DATE）。
    if "date" in out.columns:
        out["date"] = pd.to_datetime(out["date"], errors="coerce").dt.strftime("%Y%m%d")
    # seal_fund_val：重放 API 分支的解析（依据见 docstring），复用已存列、不造值。
    if "seal_fund" in out.columns:
        out["seal_fund_val"] = _parse_seal_fund(out["seal_fund"].astype(str))
    return out


def get_zt_pool(date: str | None = None, force_refresh: bool = False) -> pd.DataFrame:
    """获取涨停板池 — DB优先，API补充"""
    from data.database import get_zt_pool_db, insert_zt_pool

    if date is None:
        date = _today_str()

    # 1) DB 优先（归一化为业务列名后再返回，与 API 分支列名口径一致）
    if not force_refresh:
        cached = get_zt_pool_db(trade_date=date, pool_type="zt")
        if not cached.empty:
            return _normalize_zt_db_rows(cached)

    # 2) API
    df = _fetch_zt_pool(date)
    if not df.empty:
        df["date"] = date
        try:
            insert_zt_pool(df, date, "zt")
        except Exception as e:
            logger.warning("写入 zt_pool_daily(zt) 失败 date=%s: %s", date, e)
    return df


def get_zt_strong(force_refresh: bool = False) -> pd.DataFrame:
    """获取强势股池（连续涨停）— DB优先，API补充"""
    from data.database import get_zt_pool_db, insert_zt_pool

    date = _today_str()
    if not force_refresh:
        cached = get_zt_pool_db(trade_date=date, pool_type="strong")
        if not cached.empty:
            return _normalize_zt_db_rows(cached)

    df = _fetch_zt_strong()
    if not df.empty:
        try:
            insert_zt_pool(df, date, "strong")
        except Exception as e:
            logger.warning("写入 zt_pool_daily(strong) 失败 date=%s: %s", date, e)
    return df


def get_zt_broken(force_refresh: bool = False) -> pd.DataFrame:
    """获取炸板股池 — DB优先，API补充"""
    from data.database import get_zt_pool_db, insert_zt_pool

    date = _today_str()
    if not force_refresh:
        cached = get_zt_pool_db(trade_date=date, pool_type="broken")
        if not cached.empty:
            return _normalize_zt_db_rows(cached)

    df = _fetch_zt_broken()
    if not df.empty:
        try:
            insert_zt_pool(df, date, "broken")
        except Exception as e:
            logger.warning("写入 zt_pool_daily(broken) 失败 date=%s: %s", date, e)
    return df


def get_zt_previous(date: str | None = None, force_refresh: bool = False) -> pd.DataFrame:
    """获取昨日涨停股今日表现 — DB优先，API补充"""
    from data.database import get_zt_pool_db, insert_zt_pool

    if date is None:
        date = _today_str()

    if not force_refresh:
        cached = get_zt_pool_db(trade_date=date, pool_type="previous")
        if not cached.empty:
            return _normalize_zt_db_rows(cached)

    df = _fetch_zt_previous(date)
    if not df.empty:
        df["query_date"] = date
        try:
            insert_zt_pool(df, date, "previous")
        except Exception as e:
            logger.warning("写入 zt_pool_daily(previous) 失败 date=%s: %s", date, e)
    return df


def get_zt_summary(date: str | None = None, force_refresh: bool = False) -> dict:
    """获取涨停板综合摘要：涨停数、炸板数、连板分布、行业分布"""
    zt = get_zt_pool(date, force_refresh)
    broken = get_zt_broken(force_refresh)
    strong = get_zt_strong(force_refresh)

    summary = {
        "zt_count": len(zt),
        "broken_count": len(broken),
        "strong_count": len(strong),
        "broken_rate": round(len(broken) / len(zt) * 100, 1) if len(zt) > 0 else 0,
    }

    # 连板分布 (从强势股池)
    if not strong.empty and "consecutive_days" in strong.columns:
        board_dist = strong["consecutive_days"].value_counts().sort_index().to_dict()
        summary["board_distribution"] = board_dist
    else:
        summary["board_distribution"] = {}

    # 行业分布 (TOP10)
    if not zt.empty and "industry" in zt.columns:
        ind_dist = zt["industry"].value_counts().head(10).to_dict()
        summary["top_industries"] = ind_dist
    else:
        summary["top_industries"] = {}

    return summary
