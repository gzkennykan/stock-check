"""融资融券：**交易所官方**取数与合并（替代金十源）。

为什么需要这个模块（2026-11-23 诊断）
--------------------------------------
``data/margin.py`` 的 ``_fetch_margin_sse/_szse`` 走 akshare 的
``macro_china_market_margin_sh/sz``，而这两个函数底层是**金十数据**的第三方 JSON：

    https://cdn.jin10.com/data_center/reports/fs_1.json

实测（2026-11-23）：该文件 4027 条、**最新只到 2026-11-05 即停更**。
于是 ``margin_data`` 连续缺 11-06~11-20 共 11 个交易日；而 ``sync_market_extras``
是**非阻断**步骤 ⇒ 整条链照样 ``[exit code] 0``，**静默了 13 天**。

交易所官方接口仍有完整数据，本模块提供两件事：
* ``fetch_sse``      —— 沪市，``ak.stock_margin_sse(start_date, end_date)``，**支持区间**；
* ``fetch_szse_one`` —— 深市，``ak.stock_margin_szse(date)``，**仅单日**（需逐日循环）；
* ``build_rows``     —— 按方案 A 口径合成 ``margin_data`` 的行。

🔴 口径（方案 A，用户 2026-11-23 拍板）
--------------------------------------
与库内 2010-03-31~2026-11-05 的既有 4030 行**保持完全一致**：

| margin_data 列 | 沪市（元 / 股） | 深市（亿元 / 亿股，×1e8） |
|---|---|---|
| ``margin_balance`` | 融资余额 | 融资余额 |
| ``margin_buy`` | 融资买入额 | 融资买入额 |
| ``short_balance`` | 融券余量金额 | 融券余额 |
| ``short_sell`` | 融券卖出量 | **不取**（见下） |
| ``net_margin`` | 两接口均无「融资偿还额」→ 如实 NULL | 同左 |

🔴 **为什么 ``short_sell`` 只取沪市**：库内历史 4030 行的 ``short_sell`` 实为
**沪市单市值**（金十口径不含深市）。实测 11-05 两源对照：官方（沪+深）140,109,879
vs 金十 87,109,879，差 **+60.84%**。若此处改成沪深合计，11-05 前后会出现口径跳变，
污染同比。宁可「不完整但一致」。

⚠️ **单位陷阱**：深市接口返回「亿元 / 亿股」，沪市返回「元 / 股」——
深市三个金额列必须 ×1e8，否则沪深两边差 8 个数量级。
"""
from __future__ import annotations

import logging
import time

import pandas as pd

logger = logging.getLogger(__name__)

#: 深市接口单位（亿元/亿股）→ 元/股的换算系数。
YI = 1e8

#: akshare 在「区间内无数据」时（典型场景：当日两融数据尚未发布，T+1 才公布）
#: 内部不做空判断，而是拿 0 行的 DataFrame 去赋列名，于是抛
#: ``ValueError: Length mismatch: Expected axis has 0 elements, new values have N elements``。
#: 这是业务上的「无新数据」，不是故障 —— 必须与真故障区分开，否则每天 18:00
#: 同步都会把 margin 判成 FAIL（2026-11-23 实测踩到）。
_NO_DATA_MARKERS = ("Length mismatch", "0 elements")


def _is_no_data_error(exc: BaseException) -> bool:
    """判断异常是否只是「上游暂无该日期数据」（akshare 空响应指纹）。"""
    if not isinstance(exc, ValueError):
        return False
    msg = str(exc)
    return all(m in msg for m in _NO_DATA_MARKERS)


def fetch_sse(start_ymd: str, end_ymd: str) -> pd.DataFrame:
    """沪市官方汇总（一次取区间）。

    返回列：``date`` / ``margin_balance`` / ``margin_buy`` / ``short_balance`` / ``short_sell``，
    单位均为元/股。
    """
    import akshare as ak

    try:
        raw = ak.stock_margin_sse(start_date=start_ymd, end_date=end_ymd)
    except ValueError as exc:
        if _is_no_data_error(exc):
            logger.info("沪市两融 %s~%s 暂无数据（判定为尚未发布）", start_ymd, end_ymd)
            return pd.DataFrame()
        raise
    if raw is None or raw.empty:
        return pd.DataFrame()

    # 🔴 按列名取（禁位置索引）；缺列直接报错，暴露上游字段变更而不是静默出错
    need = ["信用交易日期", "融资余额", "融资买入额", "融券余量金额", "融券卖出量"]
    miss = [c for c in need if c not in raw.columns]
    if miss:
        raise KeyError(f"沪市两融接口缺列 {miss}，实际列={list(raw.columns)}")

    out = pd.DataFrame({
        "date": pd.to_datetime(raw["信用交易日期"].astype(str), format="%Y%m%d",
                               errors="coerce"),
        "margin_balance": pd.to_numeric(raw["融资余额"], errors="coerce"),
        "margin_buy": pd.to_numeric(raw["融资买入额"], errors="coerce"),
        "short_balance": pd.to_numeric(raw["融券余量金额"], errors="coerce"),
        "short_sell": pd.to_numeric(raw["融券卖出量"], errors="coerce"),
    })
    return out.dropna(subset=["date"]).reset_index(drop=True)


def fetch_szse_one(day_ymd: str) -> dict | None:
    """深市官方汇总单日；返回已换算成「元 / 股」的 dict（**不含** ``short_sell``）。"""
    import akshare as ak

    try:
        raw = ak.stock_margin_szse(date=day_ymd)
    except ValueError as exc:
        if _is_no_data_error(exc):
            logger.info("深市两融 %s 暂无数据（判定为尚未发布）", day_ymd)
            return None
        raise
    if raw is None or raw.empty:
        return None
    need = ["融资余额", "融资买入额", "融券余额"]
    miss = [c for c in need if c not in raw.columns]
    if miss:
        raise KeyError(f"深市两融接口缺列 {miss}，实际列={list(raw.columns)}")
    row = raw.iloc[0]
    return {
        "margin_balance": float(row["融资余额"]) * YI,
        "margin_buy": float(row["融资买入额"]) * YI,
        "short_balance": float(row["融券余额"]) * YI,
    }


def build_rows(dates: list[str], sleep_s: float = 0.6,
               verbose: bool = False) -> tuple[pd.DataFrame, list[str]]:
    """按方案 A 口径合成待写行；返回 ``(df, 失败日期列表)``。

    ``dates`` 为 ``YYYY-MM-DD`` 列表。沪市走一次区间调用，深市逐日（带节流）。
    """
    if not dates:
        return pd.DataFrame(), []

    d0 = min(dates).replace("-", "")
    d1 = max(dates).replace("-", "")
    sse = fetch_sse(d0, d1)
    if verbose:
        print(f"[margin] 沪市返回 {len(sse)} 个交易日")
    if sse.empty:
        return pd.DataFrame(), list(dates)

    sse_by_day = {d.strftime("%Y-%m-%d"): r
                  for d, r in zip(sse["date"], sse.to_dict("records"))}

    rows: list[dict] = []
    failed: list[str] = []
    for i, d in enumerate(dates):
        s = sse_by_day.get(d)
        if s is None:
            failed.append(d)
            if verbose:
                print(f"  [skip] {d} 沪市无数据")
            continue
        if i:
            time.sleep(sleep_s)             # 深市逐日请求，节流避免被限
        try:
            z = fetch_szse_one(d.replace("-", ""))
        except Exception as exc:            # noqa: BLE001 - 单日失败不中断整体
            failed.append(d)
            if verbose:
                print(f"  [skip] {d} 深市失败: {type(exc).__name__}")
            continue
        if z is None:
            failed.append(d)
            if verbose:
                print(f"  [skip] {d} 深市无数据")
            continue

        rows.append({
            "trade_date": pd.Timestamp(d),
            "market": "merged",
            "margin_balance": s["margin_balance"] + z["margin_balance"],
            "margin_buy": s["margin_buy"] + z["margin_buy"],
            "short_balance": s["short_balance"] + z["short_balance"],
            # 🔴 方案 A：只取沪市，与库内历史 4030 行口径一致
            "short_sell": s["short_sell"],
            "net_margin": None,
        })
        if verbose:
            print(f"  [ok]   {d}  融资余额 {rows[-1]['margin_balance']/YI/1e4:.2f} 万亿")

    return pd.DataFrame(rows), failed
