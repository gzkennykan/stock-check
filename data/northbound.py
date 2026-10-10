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


# ``northbound_flow`` 表除 ``updated_at`` 外的业务列（顺序无关，insert 按列名写入）。
_DB_FLOW_COLUMNS = ("trade_date", "total_buy", "total_sell",
                    "net_flow", "sh_buy", "sh_sell", "sz_buy", "sz_sell")

# akshare 汇总（中文列）→ ``northbound_flow`` 表列 的**显式映射**（按列名，严禁按位置/序号）。
# 仅映射语义可信的列；表中无对应字段的列一律**故意不写入**（映射表详见交付报告）。
_SUMMARY_TO_DB_COLUMNS = {
    "交易日": "trade_date",
    "成交净买额": "net_flow",        # 北向净买额（亿元）≈ 净流入
}
# 表主键列；汇总缺此列即无法落库 → 响亮失败（绝不静默写半张表）。
_SUMMARY_REQUIRED_COLUMNS = ("交易日",)


def _summary_rows_for_db(df: pd.DataFrame) -> pd.DataFrame:
    """把 akshare 中文列汇总映射为 ``northbound_flow`` 行（**按列名**映射）。

    - 缺必需列 → 抛 ``ValueError``（响亮失败，绝不静默写半张表或用空值蒙混）；
    - 只保留表中确实存在的业务列（未映射的列无对应字段，故意不写入）；
    - 沪股通/深股通是同一天两行，而表主键是唯一 ``trade_date`` → 按日聚合；
    - 其余业务列补 ``None``，与 ``fetch_northbound_flow`` 的 API 路径口径一致
      （``insert_northbound_flow`` 的 SQL 会 SELECT 全部 8 列，缺列会 BinderException）。
    """
    missing = [c for c in _SUMMARY_REQUIRED_COLUMNS if c not in df.columns]
    if missing:
        raise ValueError(
            f"北向汇总缺少必需列 {missing}；实际列={list(df.columns)}")

    src = df
    # 只取北向通道（沪股通/深股通），排除南向港股通 —— 本表语义为「北向资金」。
    if "资金方向" in src.columns:
        north = src[src["资金方向"].astype(str) == "北向"]
        if not north.empty:
            src = north

    rows = src.rename(columns=_SUMMARY_TO_DB_COLUMNS)
    keep = [c for c in ("trade_date", "net_flow") if c in rows.columns]
    rows = rows[keep].copy()
    rows["trade_date"] = pd.to_datetime(rows["trade_date"])
    if "net_flow" in rows.columns:
        rows["net_flow"] = pd.to_numeric(rows["net_flow"], errors="coerce")
        rows = rows.groupby("trade_date", as_index=False)["net_flow"].sum()
    else:
        rows = rows.drop_duplicates(subset="trade_date")

    for col in _DB_FLOW_COLUMNS:            # 补齐全表业务列，缺列以 None 表示
        if col not in rows.columns:
            rows[col] = None
    return rows[list(_DB_FLOW_COLUMNS)]


def fetch_northbound_summary() -> pd.DataFrame:
    """获取当日北向资金市场汇总（沪股通/深股通分别统计）— DB优先，API补充"""
    from data.database import get_northbound_flow_db, insert_northbound_flow

    # 1) DB 优先（今天的）
    try:
        cached = get_northbound_flow_db(n_days=1)
        if not cached.empty:
            return cached
    except Exception:
        pass

    # 2) API
    import akshare as ak
    try:
        df = ak.stock_hsgt_fund_flow_summary_em()
        if df is not None and not df.empty:
            # 写入 DB（按列名映射，不再靠英文字面列名碰运气）
            try:
                rows = _summary_rows_for_db(df)
                # 仅当确有可信净额才写：北向净买额自 2024-08 起恒为 0，用 0 占位会
                # 经 trade_date 去重污染 fetch_northbound_flow 的 total_buy 序列
                # （同日期主键已存在 → 后续真实成交额永远写不进）。无有效净额时跳过。
                has_net = ("net_flow" in rows.columns
                           and rows["net_flow"].notna().any()
                           and float(rows["net_flow"].abs().sum()) > 0)
                if has_net:
                    insert_northbound_flow(rows)
                else:
                    print("[northbound_summary] 北向净买额全为 0/空"
                          "（2024-08 起停止披露）→ 跳过写库，避免污染 total_buy 序列")
            except Exception as exc:
                # 缺列 / 写库失败：可见但不中断，返回值不受影响
                print(f"[northbound_summary] 写库跳过：{exc!r}")
        return df if df is not None else pd.DataFrame()
    except Exception:
        try:
            return get_northbound_flow_db(n_days=1)
        except Exception:
            return pd.DataFrame()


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
