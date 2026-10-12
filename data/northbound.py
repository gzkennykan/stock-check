"""
北向资金数据模块：沪股通/深股通资金流向分析
数据源: 东方财富 datacenter-web API
"""
import time
import random
import pandas as pd
from pathlib import Path
from utils import retry, resilient_get, resilient_session

_CACHE_DIR = Path(__file__).parent.parent / "data_cache"
_NB_FLOW_CACHE = _CACHE_DIR / "northbound_flow.csv"

# 🔴 东财 ``DEAL_AMT`` 的单位是**百万元**（10^6 元）；换算成**亿元**（10^8 元）要除以 100。
# 本行曾经写成 ``/ 10000``（误当「万元」处理），使 ``northbound_flow.total_buy`` 与
# ``fetch_northbound_flow()`` 返回的 ``deal_amt`` 全列**低估 100×**，
# 而 ``tabs/tab12_northbound.py`` 的图表标题写着「（亿元）」→ UI 一直显示小 100 倍的数字。
# 证据（2026-10-09 真机验收）：
#   ① ``MUTUAL_TYPE="005"`` 的 DEAL_AMT = ``001``(沪股通) + ``003``(深股通)，通道选择正确；
#   ② 2014-11-17（沪股通开通首日）取 1.2082，公开成交额 ≈ 120.8 亿 → 恰为 100 倍；
#   ③ 库内交叉验证：北向 / 全市场成交额占比 ×1 = 0.12~0.16%（不可能），
#      ×100 = 11.5~15.7%（跨 2021/2024/2026 稳定，正合历史 10~15%）。
# ⚠️ 改动本常量必须同步 `tools/` 的 ``UPDATE northbound_flow SET total_buy = total_buy * 100``
#   回补迁移，否则新旧行会差 100 倍。守卫见 ``tests/test_northbound_units.py``。
_DEAL_AMT_PER_YI = 100.0


def fetch_northbound_flow(start_date: str = None, end_date: str = None,
                          force_refresh: bool = False) -> pd.DataFrame:
    """
    获取北向资金每日总成交额历史数据（亿元）— DB优先，**DB 陈旧时自愈改走 API**。

    返回 DataFrame，日期索引，含 deal_amt（总成交额，**亿元**）。
    上游 ``DEAL_AMT`` 单位为百万元，按 ``_DEAL_AMT_PER_YI`` 换算（见该常量处的证据链）。
    注：每日净买入/净卖出数据已于2024年8月停止披露，不再返回。

    Parameters
    ----------
    start_date, end_date : str, optional
        日期区间过滤（"YYYY-MM-DD"）。
    force_refresh : bool
        为 True 时跳过 DB 缓存、强制走 API；默认 False = DB 优先，但 DB 落后库内
        最新交易日时会自动让路给 API（避免把陈旧数据永久锁死在库里）。
    """
    from data.database import (
        get_latest_trading_date,
        get_northbound_flow_db,
        insert_northbound_flow,
    )

    # 1) DB 优先 —— 必须**同时**满足三个条件才直接返回：
    #    ① 未强制刷新  ② cached 非空  ③ DB 不落后库内最新交易日。
    #    任一不满足都继续往下走 API（自愈），避免「非空即返回」的自锁陈旧。
    try:
        cached = get_northbound_flow_db(n_days=2000)
        if not force_refresh and not cached.empty and "trade_date" in cached.columns:
            # DB 表无 deal_amt 列，从 total_buy 回填，保证下游读取逻辑一致
            if "deal_amt" not in cached.columns and "total_buy" in cached.columns:
                cached = cached.copy()
                cached["deal_amt"] = cached["total_buy"]
            cached = cached.set_index("trade_date").sort_index()
            # 新鲜度判据必须在按 start_date/end_date 切片**之前**算，
            # 否则判据会被调用方传入的区间改变语义。
            latest_trading = get_latest_trading_date()
            if latest_trading is not None and len(cached.index) > 0:
                db_max = pd.Timestamp(cached.index.max()).normalize()
                db_latest = pd.Timestamp(latest_trading).normalize()
                if db_max >= db_latest:
                    if start_date:
                        cached = cached.loc[cached.index >= start_date]
                    if end_date:
                        cached = cached.loc[cached.index <= end_date]
                    return cached
            # 库内最新交易日缺失 / DB 落后 → 视为不新鲜，继续走 API 自愈
    except Exception:
        pass

    # 2) API
    try:
        url = "https://datacenter-web.eastmoney.com/api/data/v1/get"
        all_records = []
        page = 1
        session = resilient_session()
        while True:
            params = {
                "sortColumns": "TRADE_DATE",
                "sortTypes": "-1",
                "pageSize": "1000",
                "pageNumber": str(page),
                "reportName": "RPT_MUTUAL_DEAL_HISTORY",
                "columns": "TRADE_DATE,DEAL_AMT",
                "source": "WEB",
                "client": "WEB",
                "filter": '(MUTUAL_TYPE="005")',
            }
            r = resilient_get(url, params=params, timeout=30, session=session)
            data = r.json()
            if not data.get("success"):
                break
            r_data = data["result"]
            if r_data is None:
                break
            records = r_data.get("data") or []
            all_records.extend(records)
            if page >= (r_data.get("pages") or 1):
                break
            page += 1
            time.sleep(random.uniform(0.3, 0.8))

        if not all_records:
            return _load_nb_cache(start_date, end_date)

        df = pd.DataFrame(all_records)
        result = pd.DataFrame()
        result["date"] = pd.to_datetime(df["TRADE_DATE"])
        result["deal_amt"] = (pd.to_numeric(df["DEAL_AMT"], errors="coerce")
                              / _DEAL_AMT_PER_YI)
        result = result.set_index("date").sort_index()
        result = result.dropna(subset=["deal_amt"])

        # 3) 写入 DB（API 只披露总成交额 DEAL_AMT，其余字段置空）
        try:
            db_df = pd.DataFrame({
                "trade_date": result.index,
                "total_buy": result["deal_amt"].to_numpy(),
                "total_sell": None,
                "net_flow": None,
                "sh_buy": None,
                "sh_sell": None,
                "sz_buy": None,
                "sz_sell": None,
            })
            insert_northbound_flow(db_df)
        except Exception as exc:
            # 写库失败不得影响本次返回值，但必须可见（不再静默吞掉）。
            print(f"[northbound_flow] 写库失败（不影响本次返回）：{exc!r}")

        if start_date:
            result = result.loc[result.index >= start_date]
        if end_date:
            result = result.loc[result.index <= end_date]
        return result
    except Exception:
        return _load_nb_cache(start_date, end_date)


def _load_nb_cache(start_date=None, end_date=None) -> pd.DataFrame:
    """加载北向资金缓存数据"""
    if _NB_FLOW_CACHE.exists():
        try:
            df = pd.read_csv(_NB_FLOW_CACHE, index_col=0, parse_dates=True)
            df = df.sort_index()
            if start_date:
                df = df.loc[df.index >= start_date]
            if end_date:
                df = df.loc[df.index <= end_date]
            return df
        except Exception:
            return pd.DataFrame()
    return pd.DataFrame()


# 沪深港通汇总的**业务规范列集**（= akshare ``stock_hsgt_fund_flow_summary_em`` 原始列名）。
# 两条取数分支（DB / API）返回前都必须归一为这 13 个中文列、且顺序一致（契约锁见测试）。
_SUMMARY_COLUMNS = (
    "交易日", "类型", "板块", "资金方向", "交易状态", "成交净买额",
    "资金净流入", "当日资金余额", "上涨数", "持平数", "下跌数",
    "相关指数", "指数涨跌幅",
)

# akshare 汇总（中文列）→ ``northbound_summary`` 表物理列 的**显式映射**（按列名，严禁按位置/序号）。
_SUMMARY_TO_DB = {
    "交易日": "trade_date", "类型": "channel", "板块": "board",
    "资金方向": "direction", "交易状态": "status_code", "成交净买额": "net_buy",
    "资金净流入": "net_inflow", "当日资金余额": "balance", "上涨数": "up_count",
    "持平数": "flat_count", "下跌数": "down_count", "相关指数": "related_index",
    "指数涨跌幅": "index_pct",
}
# 反查：物理列 → 中文业务列（领域层归一用）。
_SUMMARY_DB_TO_CN = {v: k for k, v in _SUMMARY_TO_DB.items()}
# 新表主键列；汇总缺任一即无法落库 → 响亮失败（绝不静默写半张表）。
_SUMMARY_REQUIRED_COLUMNS = ("交易日", "板块")


def _summary_rows_for_db(df: pd.DataFrame) -> pd.DataFrame:
    """把 akshare 中文列汇总映射为 ``northbound_summary`` **物理列**行（**按列名**映射）。

    - 缺必需列（PK 两列 ``交易日``/``板块``）→ 抛 ``ValueError``（响亮失败，绝不静默写半张表）；
    - 🔴 **显式断言全部映射目标列都在场**：``_explicit_insert``
      （``data/database.py``）会按 ``df.columns ∩ table_cols`` **静默丢弃**表外列
      ⇒ 若此处不显式断言，上游一改列名就会变成「少写几列但照样返回成功」的同族静默丢列；
    - ``drop_duplicates(subset=["trade_date", "board"])``（PK 兜底，防上游未来改版）；
    - 返回列顺序 = ``list(_SUMMARY_TO_DB.values())``。

    ⚠️ **不**做「只取北向通道」的过滤：本表保留全部 4 行（含南向港股通），
       由 UI 层诚实标注「含北向/南向」（Lead 已裁定）。
    """
    missing = [c for c in _SUMMARY_REQUIRED_COLUMNS if c not in df.columns]
    if missing:
        raise ValueError(
            f"北向汇总缺少必需列 {missing}；实际列={list(df.columns)}")

    rows = df.rename(columns=_SUMMARY_TO_DB)
    target_cols = list(_SUMMARY_TO_DB.values())
    absent = [c for c in target_cols if c not in rows.columns]
    if absent:
        # 绝不让「上游少列 → _explicit_insert 静默丢列」发生。
        raise ValueError(
            f"北向汇总映射后缺列 {absent}（_explicit_insert 会静默丢弃表外列，"
            f"故必须在此响亮失败）；实际列={list(df.columns)}")

    rows = rows[target_cols].copy()
    rows["trade_date"] = pd.to_datetime(rows["trade_date"])
    rows = rows.drop_duplicates(subset=["trade_date", "board"])
    return rows[target_cols]


def _db_rows_to_summary(rows: pd.DataFrame) -> pd.DataFrame:
    """领域层归一（``8e639aa`` 铁律）：``northbound_summary`` **物理列** → 中文业务列。

    - 按 ``_SUMMARY_DB_TO_CN`` 反查重命名；
    - 缺任一业务列即抛错（**不许静默丢列**）；
    - 返回列按 ``_SUMMARY_COLUMNS`` **定序** —— 与 API 分支返回形态**逐字一致**。
    """
    if rows is None or rows.empty:
        return pd.DataFrame(columns=list(_SUMMARY_COLUMNS))
    rename = {c: _SUMMARY_DB_TO_CN[c] for c in rows.columns if c in _SUMMARY_DB_TO_CN}
    out = rows.rename(columns=rename)
    missing = [c for c in _SUMMARY_COLUMNS if c not in out.columns]
    if missing:
        raise ValueError(
            f"northbound_summary 物理列归一后缺业务列 {missing}；实际列={list(rows.columns)}")
    return out[list(_SUMMARY_COLUMNS)].copy()


def fetch_northbound_summary(force_refresh: bool = False) -> pd.DataFrame:
    """获取沪深港通**当日市场汇总**（沪股通/深股通/港股通(沪)/(深) 各一行）——
    DB 优先，**DB 陈旧时自愈改走 API**（对齐 ``fetch_northbound_flow`` 的三段式）。

    返回列恒为 ``_SUMMARY_COLUMNS``（13 个中文业务列，两条分支逐字一致）：
    DB 分支读 ``northbound_summary`` 后由 ``_db_rows_to_summary`` 归一，
    API 分支读 akshare 后经 ``_summary_rows_for_db`` → ``_db_rows_to_summary`` 归一。

    Parameters
    ----------
    force_refresh : bool
        为 True 时跳过 DB 缓存、强制走 API（``tools/sync_market_extras`` 的每日刷新用）；
        默认 False = DB 优先，但 DB 落后库内最新交易日时自动让路给 API。
    """
    from data.database import (
        get_latest_trading_date,
        get_northbound_summary_db,
        insert_northbound_summary,
    )

    cached = pd.DataFrame()

    # 1) DB 优先 —— 必须**同时**满足三个条件才直接返回：
    #    ① 未强制刷新  ② cached 非空  ③ DB 最新日 >= 库内最新交易日。
    #    任一不满足都继续往下走 API（自愈），避免「非空即 return」的自锁陈旧。
    try:
        cached = get_northbound_summary_db()
        if not force_refresh and not cached.empty and "trade_date" in cached.columns:
            db_max = pd.Timestamp(cached["trade_date"].max()).normalize()
            latest_trading = get_latest_trading_date()
            if latest_trading is not None and db_max >= pd.Timestamp(latest_trading).normalize():
                return _db_rows_to_summary(cached)
            # 库内最新交易日缺失 / DB 落后 → 视为不新鲜，继续走 API 自愈
    except Exception:
        pass

    # 2) API
    try:
        import akshare as ak
        df = ak.stock_hsgt_fund_flow_summary_em()
    except Exception:
        df = None

    if df is not None and not df.empty:
        rows = None
        try:
            rows = _summary_rows_for_db(df)
        except Exception as exc:
            # 缺列（上游形态变了）→ 归一失败，可见但不静默；落到下方兜底。
            print(f"[northbound_summary] 归一失败（缺列？）：{exc!r}")
        if rows is not None:
            # 🔴 北向净买额自 2024-08 停披露；该字段落库目标已改为 ``northbound_summary.net_buy``，
            #    不再写 ``northbound_flow.net_flow``（旧 ``has_net`` 守卫正是为掩盖表结构冲突
            #    而加的死路径，已删除）。
            try:
                insert_northbound_summary(rows)
            except Exception as exc:
                # 写库失败不得影响本次返回值，但必须可见（不再静默吞掉）。
                print(f"[northbound_summary] 写库跳过：{exc!r}")
            return _db_rows_to_summary(rows)

    # 3) 兜底：API 失败 / 上游形态异常 → 再试一次 DB → 仍空则返回空 DataFrame（不抛到 UI）。
    try:
        fallback = get_northbound_summary_db()
        if not fallback.empty:
            return _db_rows_to_summary(fallback)
    except Exception:
        pass
    return pd.DataFrame(columns=list(_SUMMARY_COLUMNS))


@retry(times=2, delay=1.0)
def fetch_northbound_individual(symbol: str):
    """获取单只股票的北向资金持仓历史（季度数据，数据源: 东方财富 datacenter-web）
    返回 (DataFrame, name) 元组，name 为股票中文名称
    """
    try:
        code = symbol.zfill(6)
        market = "SH" if code.startswith("6") else "SZ"
        secucode = f"{code}.{market}"

        url = "https://datacenter-web.eastmoney.com/api/data/v1/get"
        all_records = []
        stock_name = ""
        page = 1
        session = resilient_session()
        while True:
            params = {
                "sortColumns": "TRADE_DATE",
                "sortTypes": "-1",
                "pageSize": "500",
                "pageNumber": str(page),
                "reportName": "RPT_MUTUAL_HOLDSTOCKNDATE_STA_NEW",
                "columns": "ALL",
                "source": "WEB",
                "client": "WEB",
                "filter": f'(INTERVAL_TYPE="001")(SECUCODE="{secucode}")',
            }
            r = resilient_get(url, params=params, timeout=30, session=session)
            data = r.json()
            if not data.get("success"):
                break
            result = data["result"]
            if result is None:
                break
            records = result.get("data") or []
            all_records.extend(records)
            if not stock_name and records:
                stock_name = records[0].get("SECURITY_NAME", "")
            if page >= (result.get("pages") or 1):
                break
            page += 1
            time.sleep(random.uniform(0.3, 0.8))

        if not all_records:
            return pd.DataFrame(), ""

        df = pd.DataFrame(all_records)
        result = pd.DataFrame()
        result["date"] = pd.to_datetime(df["TRADE_DATE"])
        result["close"] = pd.to_numeric(df.get("CLOSE_PRICE", 0), errors="coerce")
        result["pct_change"] = pd.to_numeric(df.get("CHANGE_RATE", 0), errors="coerce")
        result["hold_shares"] = pd.to_numeric(df["HOLD_SHARES"], errors="coerce")
        result["hold_value"] = pd.to_numeric(df["HOLD_MARKET_CAP"], errors="coerce")
        result["hold_pct"] = pd.to_numeric(df.get("TOTAL_SHARES_RATIO", df.get("FREE_SHARES_RATIO", 0)), errors="coerce")
        result["free_shares_ratio"] = pd.to_numeric(df.get("FREE_SHARES_RATIO", 0), errors="coerce")
        result["participant_num"] = pd.to_numeric(df.get("PARTICIPANT_NUM", 0), errors="coerce")
        result = result.set_index("date").sort_index()
        result = result.dropna(subset=["hold_shares"])
        return result, stock_name
    except Exception:
        return pd.DataFrame(), ""
