"""
个股资金流向模块：本地 DuckDB 历史快照

数据源: 同花顺 (10jqka) → AKShare stock_fund_flow_individual()
策略: 抓取全市场排名快照存入 DuckDB fund_flow_daily 表，日积月累形成个股历史资金流档案。
      🔴 归属日 = 「库内最新交易日」(daily_kline.MAX(trade_date))，**不是** wall-clock；
      🔴 且仅在判定「已收盘」时写入（见 sync_fund_flow_snapshot / decide_snapshot_write）。
      🔴 写库前经两道无条件守卫：守卫(a) 归属日须在 daily_kline 日历内；守卫(d) 若本批与
         库内最近交易日**整日完全相同**（同花顺盘后未刷新返回的整日陈旧副本）则拒写
         （``data/database.py::_reject_stale_snapshot``，见 runbook §9.5）。

优势: 离线可用，历史越长分析越有价值。
"""
import pandas as pd
from datetime import datetime

from utils import retry
from data.database import (
    insert_fund_flow_snapshot, get_fund_flow_history,
    get_latest_trading_date, get_fund_flow_latest_date, invalidate_cache,
    StaleSnapshotError,
)


@retry(times=2, delay=2.0)
def _fetch_daily_ranking_from_10jqka() -> pd.DataFrame:
    """
    从同花顺获取当日全市场资金流向排名（约 5200 只股票）。
    返回 DataFrame: [code, name, price, pct_change, turnover_rate,
                      capital_inflow, capital_outflow, main_capital, turnover]
    """
    import akshare as ak
    try:
        raw = ak.stock_fund_flow_individual()
    except Exception as e:
        raise RuntimeError(f"同花顺资金流接口调用失败: {e}")

    if raw is None or raw.empty:
        raise RuntimeError("同花顺返回空数据")

    raw.columns = [
        "rank", "code", "name", "price", "pct_change_str", "turnover_rate_str",
        "capital_inflow_str", "capital_outflow_str", "main_capital_str", "turnover_str"
    ]

    df = raw.copy()
    df = df.drop(columns=["rank"])
    df["code"] = df["code"].astype(str).str.strip().str.zfill(6)

    # 数值清洗
    df["price"] = pd.to_numeric(df["price"], errors="coerce")
    df["pct_change"] = df["pct_change_str"].astype(str).str.replace("%", "", regex=False)
    df["pct_change"] = pd.to_numeric(df["pct_change"], errors="coerce")
    df["turnover_rate"] = df["turnover_rate_str"].astype(str).str.replace("%", "", regex=False)
    df["turnover_rate"] = pd.to_numeric(df["turnover_rate"], errors="coerce")

    # 资金列（带"亿"/"万"单位）
    from utils import parse_cn_money
    for src, dst in [
        ("capital_inflow_str", "capital_inflow"),
        ("capital_outflow_str", "capital_outflow"),
        ("main_capital_str", "main_capital"),
        ("turnover_str", "turnover"),
    ]:
        df[dst] = df[src].apply(parse_cn_money)

    df = df.drop(columns=["pct_change_str", "turnover_rate_str",
                           "capital_inflow_str", "capital_outflow_str",
                           "main_capital_str", "turnover_str"], errors="ignore")
    return df


def decide_snapshot_write(base_date: str | None, today: str) -> tuple[bool, str]:
    """判定「此刻是否应当写入资金流快照」，以及归属日应取哪天（**纯函数**，不碰库、不联网）。

    🔴 收盘后判定规则（本函数的灵魂）
    --------------------------------
    归属日 **不用** ``datetime.now()`` 的 wall-clock 日期，而是取**库内最新交易日** ``base_date``
    （= ``daily_kline`` 的 ``MAX(trade_date)``，沿用本仓 ``tools/check_data_freshness.py``
    ``choose_base_date`` 的「基准日 = 库内最新交易日」口径）。理由：周末 / 节假日打开应用时，
    wall-clock 会写出**非交易日**的日期，而库内最新交易日天然只落在真实交易日上。

    但「归属日 = base_date」还不够——必须再判「是否已收盘」，否则**盘中**打开时
    ``daily_kline`` 的最新交易日往往**还停在昨天**，此时按 base_date 写入就会
    **覆盖掉昨天收盘后的正确快照**（用盘中未收盘的脏数据污染一条本已正确的历史）。

    判定规则（严格）：
      * ``base_date is None`` → **不写**（空库 / daily_kline 无数据，没有基准日，
        绝不能凭空造一个 today 当归属日，那正是本次要治的病）。
      * ``base_date == today`` → **写**，归属日 = ``base_date``。语义：库内最新交易日
        已经是今天，说明**今日行情已入库**（当日已收盘，或盘后同步已跑过），
        此时抓到的同花顺即时快照即当日收盘态，归属正确。
      * ``base_date < today``（严格早于）→ **不写**。语义：库内最新交易日还没到今天，
        即今日行情尚未入库（可能是盘中、也可能是周末 / 节假日 / 今日同步还没跑）。
        无论哪种，此刻抓到的都**不是**一个可归属的收盘快照：直接跳过，避免覆盖历史正确值。
      * ``base_date > today`` → **不写**（异常：库内出现未来交易日，说明库或时钟异常，
        不参与快照写入，交由巡检排查）。

    :param base_date: 库内最新交易日（``'YYYY-MM-DD'``）或 ``None``。
    :param today: 本机当地日期（``'YYYY-MM-DD'``），仅用于与 ``base_date`` 比较。
    :return: ``(should_write, reason)``。
    """
    if base_date is None:
        return False, "库内无交易日基准（daily_kline 为空），无法确定归属日，跳过"
    if base_date == today:
        return True, f"库内最新交易日({base_date})即今日，判定已收盘，归属日={base_date}"
    if base_date < today:
        return False, (f"库内最新交易日({base_date})早于今天({today})，"
                       "今日行情尚未入库（盘前/盘中/周末/节假日），跳过以免覆盖收盘快照")
    return False, f"库内最新交易日({base_date})晚于今天({today})，疑似库或时钟异常，跳过"


def sync_fund_flow_snapshot(force: bool = False) -> dict:
    """同步全市场资金流快照到 DuckDB（归属日 = 库内最新交易日，且仅在收盘后写）。

    设计要点（为什么这样改）
    ------------------------
    1. **日期归属不再用 wall-clock**：归属日取 ``daily_kline`` 的 ``MAX(trade_date)``
       （经 :func:`decide_snapshot_write` 判定通过后）——周末 / 节假日打开应用不会再写出
       非交易日日期。
    2. **去掉旧 ``latest >= today`` 的 skip 陷阱**：旧逻辑「当天只写第一次」，若某天**盘中**
       （如 09:35）打开应用，落库的是**未收盘快照**，此后当天**任何**刷新都被 skip，
       **收盘后也刷不回来**。现改为：归属日判定为「已收盘」时**总是抓取并覆盖写入**
       （``INSERT OR REPLACE``，见 ``data/database.py::insert_fund_flow_snapshot``），
       于是**收盘后再跑一次就能把当天盘中写的脏快照刷成收盘版**。
    3. ``force`` 语义：本函数**不再**用 force 绕过日期判定（那会让 wall-clock 脏数据回来）。
       ``force`` 仅影响「是否抓取」——保留其为**强制重算**开关：即便当前正处盘中/非交易日
       判定为 skip，传 ``force=True`` 也会抓取并按归属日覆盖写入；这是给运维在**确知已收盘**
       时手动补数据的逃生口，默认 ``False``（安全）。但 ``force`` **不能**在库内无交易日基准
       （``base_date is None``，daily_kline 为空）时凭空造出归属日：此时一律不写、返回 skipped。
    4. **守卫(d)（陈旧副本拒写）**：即便归属日与 ``force`` 都通过，写库前仍会比对「本批 vs
       库内最近交易日」。若两者整日完全相同（同花顺盘后未刷新，原样返回上一交易日数据），
       ``insert_fund_flow_snapshot`` 抛 ``StaleSnapshotError``，此处捕获后返回 ``status="error"``
       且 ``count=0``、**一行不落库**。``force`` **不能**绕过该守卫（它只决定是否抓取）。

    返回: {"status": "ok", "count": N, "date": "...", "message": ""}
          status ∈ {"ok", "skipped", "error"}；ok 时 message 区分「新增/覆盖」，
          error 时 message 区分「抓取失败 / 写入失败 / 拒写陈旧快照」。
    """
    today = datetime.now().strftime("%Y-%m-%d")
    base_date = get_latest_trading_date()

    should_write, reason = decide_snapshot_write(base_date, today)
    if not should_write and not force:
        return {"status": "skipped", "count": 0, "date": base_date or "",
                "message": reason}

    # 🔴 守卫(c)：force 不得凭空造归属日。库内无交易日基准（daily_kline 为空）时，
    # ``today`` 是 wall-clock，可能是周末/节假日；用它当归属日正是本次要治的病，
    # 故此时**不写库**、返回 skipped（与 decide_snapshot_write 的 base_date is None 分支同源）。
    if base_date is None:
        return {"status": "skipped", "count": 0, "date": "",
                "message": "force=True 但库内无交易日基准（daily_kline 为空），"
                           "无法凭空造出归属日，跳过"}

    # 归属日 = 库内最新交易日（base_date 此处必非空；force 仅影响「是否抓取」，不改变归属日口径）。
    target_date = base_date

    # 该归属日是否已有数据 —— 仅用于区分「新增」与「覆盖」，不用于 skip。
    existing = get_fund_flow_latest_date()
    is_overwrite = bool(existing and existing >= target_date)

    try:
        df = _fetch_daily_ranking_from_10jqka()
    except Exception as e:
        return {"status": "error", "count": 0, "date": target_date,
                "message": str(e)}

    if df.empty:
        return {"status": "error", "count": 0, "date": target_date,
                "message": "同花顺返回空数据"}

    try:
        n = insert_fund_flow_snapshot(df, trade_date=target_date)
    except StaleSnapshotError as e:
        # 守卫(d)：同花顺盘后未刷新，整日返回上一交易日数据 → 拒写，未落库。
        # status="error" 是刻意选择：tools/sync_fund_flow_snapshot.py 将 error 映射为
        # rc=4 → 可被 grep 的 [WARN] 行；sync_daily.bat 的 (3.5) 步本就不阻塞。
        return {"status": "error", "count": 0, "date": target_date,
                "message": f"拒写陈旧快照（未写库）: {e}"}
    except Exception as e:
        return {"status": "error", "count": 0, "date": target_date,
                "message": f"写入DB失败: {e}"}

    # 写入成功 → 清除分析缓存，让 get_common_trading_date 等立即看到新数据
    invalidate_cache()
    action = "覆盖" if is_overwrite else "新增"
    return {"status": "ok", "count": n, "date": target_date,
            "message": f"已{action} {n} 只股票资金流快照（归属日 {target_date}）：{reason}"}


def get_individual_fund_flow(symbol: str, force_refresh: bool = False) -> pd.DataFrame | None:
    """
    从本地 DuckDB 读取个股资金流历史（最多 120 个交易日）。

    返回列:
        date, price, pct_change, turnover_rate,
        main_net (净额), capital_inflow, capital_outflow, turnover
    """
    # 确保今日快照存在
    if force_refresh:
        try:
            sync_fund_flow_snapshot(force=True)
        except Exception:
            pass

    s = str(symbol).strip().zfill(6)
    df = get_fund_flow_history(s, limit=120)
    if df is None or df.empty:
        return None
    df = df.rename(columns={"trade_date": "date"})
    return df


def get_fund_flow_summary(symbol: str, days: int = 10) -> dict | None:
    """
    从本地 DuckDB 读取个股资金流统计摘要。

    返回:
        { "latest_date", "close", "pct_change",
          "today_main_net", "today_main_net_yi",
          "mean", "median", "min", "max",
          "recent_days": [{date, main_net_yi, close}, ...] }
    """
    df = get_individual_fund_flow(symbol)
    if df is None or df.empty:
        return None

    recent = df.tail(days).copy()
    if "main_net" not in recent.columns:
        return None

    main_net = recent["main_net"].dropna()
    if main_net.empty:
        return None

    latest = recent.iloc[-1]

    recent_list = []
    for _, r in recent.iterrows():
        recent_list.append({
            "date": str(r["date"])[:10] if pd.notna(r["date"]) else "",
            "main_net_yi": round(float(r["main_net"]) / 1e8, 4) if pd.notna(r.get("main_net")) else 0,
            "close": round(float(r.get("price", 0)), 2) if pd.notna(r.get("price")) else 0,
        })

    return {
        "latest_date": str(latest["date"])[:10] if pd.notna(latest["date"]) else "",
        "close": round(float(latest.get("price", 0)), 2),
        "pct_change": round(float(latest.get("pct_change", 0)), 2),
        "today_main_net": float(main_net.iloc[-1]) if len(main_net) > 0 else 0,
        "today_main_net_yi": round(float(main_net.iloc[-1]) / 1e8, 4) if len(main_net) > 0 else 0,
        "mean": round(float(main_net.mean()) / 1e8, 4),
        "median": round(float(main_net.median()) / 1e8, 4),
        "min": round(float(main_net.min()) / 1e8, 4),
        "max": round(float(main_net.max()) / 1e8, 4),
        "recent_days": recent_list,
    }
