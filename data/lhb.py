"""
龙虎榜数据模块：新浪源（无墙）+ 个股席位明细抓取
"""
import logging
import pandas as pd
import requests
from datetime import datetime
from pathlib import Path
from utils import retry

logger = logging.getLogger(__name__)

_LHB_CACHE_DIR = Path(__file__).parent.parent / "data_cache"
_LHB_SEAT_DIR = _LHB_CACHE_DIR / "lhb_seats"


def _lhb_daily_cache_path(date: str) -> Path:
    """返回指定日期的龙虎榜缓存文件路径"""
    return _LHB_CACHE_DIR / f"_lhb_daily_{date}.csv"


def _cleanup_old_lhb_caches(keep_days: int = 7):
    """清理超过 keep_days 天的旧龙虎榜缓存文件"""
    import time
    cutoff = time.time() - keep_days * 86400
    for f in _LHB_CACHE_DIR.glob("_lhb_daily_*.csv"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
        except Exception as e:
            logger.warning("清理旧龙虎榜缓存失败 %s: %s", f, e)


def _lhb_type(symbol: str) -> str:
    """根据代码判断龙虎榜 type 参数: 01=上海, 02=深圳"""
    s = str(symbol).strip()
    if s.startswith(("6", "5", "9")):
        return "01"
    elif s.startswith(("0", "3", "2")):
        return "02"
    return "02"


def _today_str() -> str:
    return datetime.now().strftime("%Y%m%d")


#: 上游（akshare ``stock_lhb_detail_daily_sina`` 已归一）日榜列名 → 本模块业务列名。
#: **按列名取列，严禁按位置/序号**：上游列序一旦漂移，按位置会静默错列；按列名则响亮失败。
#: 实测 2026-10-09 / 2026-10-12 上游列名恒为这 7 个（另有 ``序号``，本模块不使用）。
_LHB_DAILY_SRC_MAP = {
    "股票代码": "code", "股票名称": "name", "收盘价": "close",
    "对应值": "pct_change", "成交量": "volume", "成交额": "turnover", "指标": "reason",
}

#: 上游（akshare ``stock_lhb_ggtj_sina``）个股上榜统计列名 → 本模块业务列名。
#: **按列名取列，严禁按位置/序号**：上游列序一旦漂移，按位置会静默错列；按列名则响亮失败。
#: akshare 1.18.64 stock_feature/stock_lhb_sina.py:115-124 显式赋值 8 列、顺序固定
#: （另有 ``股票名称``，本模块不使用）。
_LHB_GGTJ_SRC_MAP = {
    "股票代码": "code",
    "上榜次数": "onboard_days",
    "累积购买额": "accum_buy",
    "累积卖出额": "accum_sell",
    "净额": "net_buy",
    "买入席位数": "buy_seat_count",
    "卖出席位数": "sell_seat_count",
}

#: 上游（akshare ``stock_lhb_jgmx_sina``）机构席位明细列名 → 本模块业务列名。
#: **按列名取列，严禁按位置/序号**：上游列序一旦漂移，按位置会静默错列；按列名则响亮失败。
#: akshare 1.18.64 stock_feature/stock_lhb_sina.py:236-246 无显式 columns 赋值，
#: 列名继承 pd.read_html 页面表头，共 5 列（另有 ``股票名称``，本模块不使用）。
_LHB_JGMX_SRC_MAP = {
    "股票代码": "code",
    "交易日期": "date",
    "机构席位买入额": "inst_buy",
    "机构席位卖出额": "inst_sell",
}


@retry(times=2, delay=1.0)
def _fetch_lhb_daily_sina(date: str) -> pd.DataFrame:
    """封装 AKShare stock_lhb_detail_daily_sina；**按列名**映射列（缺列响亮失败）。"""
    import akshare as ak
    try:
        raw = ak.stock_lhb_detail_daily_sina(date=date)
    except KeyError as e:
        # 🔴 上游该日**尚无**数据：新浪页面 div.list 里 0 张 list_table → akshare 内部
        #    big_df 为空 → big_df["股票代码"] 抛 KeyError（akshare/stock_feature/
        #    stock_lhb_sina.py:41）。这是**合法空日**（盘后发布晚于 18:00 / 周末 / 未来日），
        #    不是故障 → info 级即可。
        #    ⚠️ KeyError 也可能是上游**真改版**的信号（列名变了）；但当前实测的 KeyError
        #       全部来自空页。真改版会被下方「按列名取列 + 缺列 raise」接住 → 响亮失败，
        #       不会被这里吞掉。
        logger.info("龙虎榜该日无数据（上游空页）date=%s: %r", date, e)
        return pd.DataFrame()
    except Exception as e:
        logger.warning("龙虎榜接口调用失败，跳过该日 date=%s: %r", date, e)
        return pd.DataFrame()

    if raw is None or raw.empty:
        return pd.DataFrame()

    missing = [zh for zh in _LHB_DAILY_SRC_MAP if zh not in raw.columns]
    if missing:
        # 缺列 → 响亮失败。绝不用位置索引掩盖列序/列名漂移
        # （同族做法见 tests/test_no_positional_insert.py）。
        raise ValueError(f"龙虎榜上游列缺失 {missing}；实得列 {list(raw.columns)}")

    # 按列名（而非位置/序号）取列并重命名，再做类型归一。
    df = raw[list(_LHB_DAILY_SRC_MAP)].rename(columns=_LHB_DAILY_SRC_MAP).copy()
    for c in ("code", "name", "reason"):
        df[c] = df[c].astype(str).str.strip()
    for c in ("close", "pct_change", "volume", "turnover"):
        df[c] = pd.to_numeric(df[c], errors="coerce")

    df = df.sort_values("turnover", ascending=False).drop_duplicates(subset="code", keep="first")
    return df


@retry(times=2, delay=1.0)
def _fetch_lhb_ggtj_sina(symbol: str = "5") -> pd.DataFrame:
    """封装 AKShare stock_lhb_ggtj_sina；**按列名**映射列（缺列响亮失败）。"""
    import akshare as ak
    try:
        raw = ak.stock_lhb_ggtj_sina(symbol=symbol)
    except Exception:
        return pd.DataFrame()

    if raw is None or raw.empty or raw.shape[1] < 8:
        return pd.DataFrame()

    missing = [zh for zh in _LHB_GGTJ_SRC_MAP if zh not in raw.columns]
    if missing:
        # 缺列 → 响亮失败。绝不用位置索引掩盖列序/列名漂移
        # （同族做法见 tests/test_no_positional_insert.py）。
        raise ValueError(f"龙虎榜上游列缺失 {missing}；实得列 {list(raw.columns)}")

    # 按列名（而非位置/序号）取列并重命名，再做类型归一。
    df = raw[list(_LHB_GGTJ_SRC_MAP)].rename(columns=_LHB_GGTJ_SRC_MAP).copy()
    df["code"] = df["code"].astype(str).str.strip()
    for c in ("onboard_days", "accum_buy", "accum_sell", "net_buy",
              "buy_seat_count", "sell_seat_count"):
        df[c] = pd.to_numeric(df[c], errors="coerce")

    for c in df.columns:
        if c != "code":
            df[c] = df[c].fillna(0)
    df = df.sort_values("onboard_days", ascending=False).drop_duplicates(subset="code", keep="first")
    return df


@retry(times=2, delay=1.0)
def _fetch_lhb_jgmx_sina() -> pd.DataFrame:
    """封装 AKShare stock_lhb_jgmx_sina；**按列名**映射列（缺列响亮失败）。"""
    import akshare as ak
    try:
        raw = ak.stock_lhb_jgmx_sina()
    except Exception:
        return pd.DataFrame()

    if raw is None or raw.empty or raw.shape[1] < 5:
        return pd.DataFrame()

    missing = [zh for zh in _LHB_JGMX_SRC_MAP if zh not in raw.columns]
    if missing:
        # 缺列 → 响亮失败。绝不用位置索引掩盖列序/列名漂移
        # （同族做法见 tests/test_no_positional_insert.py）。
        raise ValueError(f"龙虎榜上游列缺失 {missing}；实得列 {list(raw.columns)}")

    # 按列名（而非位置/序号）取列并重命名，再做类型归一。
    df = raw[list(_LHB_JGMX_SRC_MAP)].rename(columns=_LHB_JGMX_SRC_MAP).copy()
    for c in ("code", "date"):
        df[c] = df[c].astype(str).str.strip()
    for c in ("inst_buy", "inst_sell"):
        df[c] = pd.to_numeric(df[c], errors="coerce")

    # 过滤当天
    today_match = datetime.now().strftime("%Y-%m-%d")
    df = df[df["date"] == today_match]
    # 同 (code) 去重：与 _fetch_lhb_daily_sina(:77) / _fetch_lhb_ggtj_sina(:105) 同口径。
    # 该源对同一只股票同一日会重复返回（实测 2026-10-09 有 000678/002487/002866/300981），
    # 不去重 → 下游 merge(code) 笛卡尔膨胀 → (symbol, trade_date) 撞主键 → 整批 0 行入库。
    # keep="first"（非 "last"）：与兄弟函数完全一致——两者都是「先按重要度排序、再保留第一条」，
    # 本文件统一约定 keep="first"；同一 (code, date) 的重复行对应同一只票同一日的同一事件，
    # 保留 API 原始首行即可。
    df = df.drop_duplicates(subset="code", keep="first")
    return df.drop(columns=["date"])


@retry(times=2, delay=1.0)
def _scrape_seat_detail(symbol: str, date: str) -> pd.DataFrame:
    """
    通过 Sina AJAX 接口获取个股龙虎榜席位买卖明细。
    date 格式: "2026-05-12"
    返回列: symbol, date, side, seat_name, buy_amount, sell_amount, net_amount
    金额单位: 万元
    """
    import json
    url = "http://vip.stock.finance.sina.com.cn/q/api/jsonp.php/var%20details=/InvestConsultService.getLHBComBSData"
    params = {"symbol": symbol, "tradedate": date, "type": "02"}
    r = requests.get(url, params=params, timeout=15,
                     headers={"Referer": "https://vip.stock.finance.sina.com.cn/"})
    if r.status_code != 200:
        return pd.DataFrame()

    # 解析 JSONP: 去除开头注释 /*...*/ 再取 var details=({...});
    text = r.text.strip()
    # 去掉开头的 JS 注释块
    if text.startswith("/*"):
        comment_end = text.find("*/")
        if comment_end > 0:
            text = text[comment_end + 2:].strip()
    prefix = "var details="
    if prefix in text:
        json_str = text[text.find(prefix) + len(prefix):].rstrip(";")
        if json_str.startswith("(") and json_str.endswith(")"):
            json_str = json_str[1:-1]
        try:
            data = json.loads(json_str)
        except json.JSONDecodeError:
            return pd.DataFrame()
    else:
        return pd.DataFrame()

    records = []
    for side_key, side_label in [("buy", "买入"), ("sell", "卖出")]:
        items = data.get(side_key, [])
        for item in items:
            rec = {
                "symbol": symbol,
                "date": date,
                "side": side_label,
                "seat_name": item.get("comName", ""),
                "buy_amount": float(item.get("buyAmount", 0)),
                "sell_amount": float(item.get("sellAmount", 0)),
                "net_amount": float(item.get("netAmount", 0)),
            }
            records.append(rec)

    if not records:
        return pd.DataFrame()
    return pd.DataFrame(records)


def get_lhb_seat_detail(symbol: str, date: str, force_refresh: bool = False) -> pd.DataFrame:
    """获取单只股票某日龙虎榜席位明细，缓存到 lhb_seats/ 目录"""
    _LHB_SEAT_DIR.mkdir(parents=True, exist_ok=True)
    cache_file = _LHB_SEAT_DIR / f"{symbol}_{date.replace('-', '')}.csv"
    if not force_refresh and cache_file.exists():
        return pd.read_csv(cache_file, dtype={"symbol": str})

    df = _scrape_seat_detail(symbol, date)
    if not df.empty:
        df.to_csv(cache_file, index=False)
    return df


# ════════════════ DB → 业务列名 契约 ════════════════
# 🔴 get_lhb_daily_db() 返回的是 lhb_daily 的**物理列名**（symbol / trade_date），
#    而 API 分支（_fetch_lhb_daily_sina 起）产出的是**业务列名**（code / date）。
#    两条分支列名不一致 ⇒ 调用方按业务列名取值时 KeyError：
#    tabs/tab9_lhb.py:117 `df_display["code"]` 就曾因此崩（2026-10-10）。
#    该缺陷长期被掩盖，因为 lhb_daily 在 2d067de 之前**恒 0 行**，DB 分支从没被走到。
#
#    统一做法：DB 分支返回前用**显式输出列白名单**归一化，使
#    「无论数据来自 DB 还是 API，本函数的输出列集合逐字相同」。
#    同族先例：data/screener.py 的 _YJBB_FIELD_MAP/_YJBB_OUTPUT_COLUMNS（写侧）、
#    data/sentiment.py:73 _normalize_cached_news、data/margin.py _db_rows_to_display。
_LHB_DB_RENAME = {"symbol": "code", "trade_date": "date"}

# 输出契约：列集合恒为这 16 列（与 API 分支完全一致），顺序固定。
# 注：lhb_daily 表**不持久化** volume（见 data/database.py:491 的 DDL），
#     故 DB 分支的 volume 恒为 NA —— 这是有意的、显式的，不是遗漏。
#     当前 UI 只用 turnover 算成交额，不依赖 volume。
_LHB_OUTPUT_COLUMNS = [
    "code", "name", "close", "pct_change", "volume", "turnover", "reason",
    "onboard_days", "accum_buy", "accum_sell", "net_buy",
    "buy_seat_count", "sell_seat_count", "inst_buy", "inst_sell", "date",
]


def _normalize_lhb_db_rows(df: pd.DataFrame) -> pd.DataFrame:
    """把 ``get_lhb_daily_db`` 的**物理列名**结果归一为与 API 分支一致的业务列名。

    Args:
        df: ``get_lhb_daily_db`` 的原始返回（列名形如 ``symbol`` / ``trade_date``）。

    Returns:
        列顺序与集合恒为 :data:`_LHB_OUTPUT_COLUMNS` 的 DataFrame；源缺列（如
        ``volume``）补 ``pd.NA``。**绝不**再把 ``symbol`` 原样透传给调用方 ——
        那正是 tab9_lhb.py:117 崩溃的成因。
    """
    if df is None or df.empty:
        return df
    out = df.rename(columns=_LHB_DB_RENAME).copy()
    # date 的类型也要对齐 API 分支：那边是 `date` 入参本身（'YYYYMMDD' 字符串），
    # 而 DB 的 trade_date 是 DATE 类型 → 统一成 'YYYYMMDD' 字符串，避免同一列
    # 在两条分支上出现 datetime64 / object 两种 dtype。
    if "date" in out.columns:
        out["date"] = pd.to_datetime(out["date"], errors="coerce").dt.strftime("%Y%m%d")
    for col in _LHB_OUTPUT_COLUMNS:
        if col not in out.columns:
            out[col] = pd.NA
    return out[_LHB_OUTPUT_COLUMNS]


def get_lhb_daily(date: str | None = None, force_refresh: bool = False) -> pd.DataFrame:
    """获取龙虎榜日榜聚合数据 — DB优先，API补充

    输出契约：无论命中 DB 分支还是 API 分支，返回列集合恒为
    :data:`_LHB_OUTPUT_COLUMNS`（``code`` / ``date`` … 业务列名）。
    """
    from data.database import get_lhb_daily_db, insert_lhb_daily

    if date is None:
        date = _today_str()

    # 1) DB 优先（归一化为业务列名后再返回，与 API 分支列集合一致）
    if not force_refresh:
        cached = get_lhb_daily_db(trade_date=date)
        if not cached.empty:
            return _normalize_lhb_db_rows(cached)

    # 2) API
    daily = _fetch_lhb_daily_sina(date)
    if daily.empty:
        return pd.DataFrame()

    try:
        ggtj = _fetch_lhb_ggtj_sina("5")
    except Exception:
        ggtj = pd.DataFrame()

    try:
        jgmx = _fetch_lhb_jgmx_sina()
    except Exception:
        jgmx = pd.DataFrame()

    merged = daily.copy()
    if not ggtj.empty:
        merged = merged.merge(ggtj, on="code", how="left")
    if not jgmx.empty:
        merged = merged.merge(jgmx, on="code", how="left")

    for col in ["onboard_days", "accum_buy", "accum_sell", "net_buy",
                "buy_seat_count", "sell_seat_count", "inst_buy", "inst_sell"]:
        if col in merged.columns:
            merged[col] = merged[col].fillna(0)
        else:
            merged[col] = 0

    merged["date"] = date

    # 兜底去重：此刻列名是 code/date，insert_lhb_daily 内部会重命名为 symbol/trade_date
    # （data/database.py:2540-2542），故等价于按主键 (symbol, trade_date) 去重
    # （PK 定义见 data/database.py:508）。
    # 这不是「用去重掩盖症状」：jgmx 的重复 code 是**源数据脏**（同一只票同一日被上游
    # 重复返回），merge(code) 只是把同一条真实事件复制了 N 份；去重是收回复制品、而非
    # 丢弃任何真实事件。它保护的是「任一上游源将来再次返回重复 code」这一情形。
    merged = merged.drop_duplicates(subset=["code", "date"], keep="first")

    # 3) 写入 DB
    try:
        insert_lhb_daily(merged)
    except Exception as e:
        # 🔴 静默吞掉写库失败正是 lhb_daily 长期陈旧的机制（异常被吞成 logger.warning，
        # 调用方以为写过了）。改为可见输出，但仍不中断：取数成功、写库失败不应崩掉整个调用。
        _msg = str(e).replace("\n", " ")[:300]
        print(f"[lhb] 写入 lhb_daily 失败 date={date}: {_msg}")
        logger.warning("写入 lhb_daily 失败 date=%s: %s", date, e)

    return merged
