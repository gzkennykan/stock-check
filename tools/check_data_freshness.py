"""数据新鲜度巡检（M12-A）——让「看着有数据、其实过期」无处可藏（**只读**）。

背景
----
本库全部业务表（含交易台账 ``trade_ledger`` 与一次性回填的 ``fund_flow_daily_em``），
其中一批是「一次性回填、无常驻更新链路」，会**静默变旧**。对量化系统而言，
「看着有数据、其实过期」比空表更危险。

⚠️ 上一段**刻意不写任何具体表的滞后数字**。本文件此前把「``northbound_flow`` 停更 38 个
交易日、``stock_news`` 7 个、``margin_data`` 3 个」当背景写死，等 ``2d067de`` 给这些表接上
每日链路后，这段背景就成了误导（2026-10-12 实测已分别变成 0 / 3 / 1）。若必须举历史例，
**务必带日期**（例：「2026-10-01 时 ``northbound_flow`` 曾停更 38 个交易日」），否则必过期。
本工具做一次**能长期跑**的巡检：对每张表报「最新业务日期 / 滞后(交易日) / 阈值 / 状态」。

🔴 核心设计（本任务的灵魂）：基准日取「库内最新交易日」，**绝不用 `date.today()`**
-------------------------------------------------------------------------
``base_date = max(daily_kline.trade_date)``，``trading_days = daily_kline`` 的去重交易日历；
滞后（lag）**按交易日**计（不是自然日）。否则国庆 / 春节长假期间，全部日频表都会
「超期」→ 假警报会让哨兵被所有人忽略。**代码中不得出现 `date.today()`。**

类别与阈值
----------
* ``daily``    —— 参与报警（``max_lag`` 见 :data:`TABLE_SPECS`）。
* ``periodic`` —— 定期财报（``report_period`` 是季度末）→ 只展示不报警。
* ``static``   —— 静态维度表（爬虫按需写入）→ 只展示不报警。
* ``event``    —— 除权除息事件（``ex_date`` 是**未来日期**，用 max 判新鲜度完全错）→ 只展示不报警。
* ``internal`` —— 前复权水位线 / 日志等内部状态 → 只展示不报警。

非 ``daily`` 四类的 ``max_lag`` 一律为 ``None``（只报不判），不产生任何 violation。

退出码
------
* ``0`` —— 全部在阈内。
* ``4`` —— 需要人工关注：有 ``daily`` 类表超期；**或** ``fund_flow_daily`` 存在落在
  ``daily_kline`` 交易日历之外（非交易日）的行；**或** ``fund_flow_daily`` 存在「整日与
  前一交易日完全相同」的陈旧副本（守卫(d) 的只读镜像，见 :func:`find_stale_snapshot_days`）；
  **或**库无法只读打开（被应用独占 / 缺失）。
  （不使用 1/2/3：``tools/check_db_integrity.py`` 已占用 0/2/3。本工具与 ``sync_daily.bat``
  的 fail-fast **无关**，不要接进去。）

「表内缺口」一节**只展示、不参与退出码**
--------------------------------------
按 ``daily_kline`` 交易日历与各 ``daily`` 表的实际日期比集合，列出最近
``GAP_LOOKBACK`` 个交易日里、落在**该表自身区间内**的缺日。``lag`` 只看
``max(date)``，**看不见中间的空洞**：2026-10-23 的 ``fund_flow_daily`` 就是这种
（链路中断没写入，当日 lag=1 在阈值内不报警；等后面数据补上、lag 归零，洞就彻底隐身）。

用法
----
    python tools/check_data_freshness.py            # 全表巡检（人读表）
    python tools/check_data_freshness.py --list     # 同上（显式）
    python tools/check_data_freshness.py --json     # 机器可读完整结果
    python tools/check_data_freshness.py --db path.duckdb   # 体检指定库

说明：本脚本**只读**（``read_only=True``），不建表、不写库、不联网、不触发任何同步/回填路径。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# ─────────────────────────── 退出码 ───────────────────────────
EXIT_OK = 0        # 全部在阈内
EXIT_STALE = 4     # 有 daily 表超期 / 有非交易日行 / 有整日陈旧副本；或库无法只读打开


# ──────────────── 「整日陈旧副本」哨兵参数 ────────────────
# 🔴 必须与 ``data/database.py`` 的 ``_STALE_COMPARE_COLS`` / ``STALE_IDENTICAL_FRACTION`` /
#    ``STALE_MIN_COMPARABLE`` **逐值一致**（tests/test_stale_snapshot_guard.py 会钉住）。
# 实测依据（2026-10-07，runbook §9.5）：6 个真实陈旧对的 identical/compared = 1.0000，
# 其余 20 个真实日对 <= 0.0002（最多 1 只/5210），相差约 5000 倍 → 阈值 0.90 绝对安全。
STALE_COMPARE_COLS = ("price", "pct_change", "turnover_rate",
                      "capital_inflow", "capital_outflow", "main_net", "turnover")
STALE_IDENTICAL_FRACTION = 0.90
STALE_MIN_COMPARABLE = 100

# ─────────────────── 「表内缺口」审计参数（只展示，不影响退出码） ───────────────────
# 🔴 为什么需要它：lag 只看 max(date)，**看不见中间的空洞**。
#    实例：2026-10-23 的 fund_flow_daily 因链路中断没写（人工补跑漏了 (3.5) 步），
#    当日 lag=1 落在阈值内 → 不报警；等 10-26 数据补上后 lag=0，这个洞就永久隐身了。
#    所以单独按「交易日历 vs 表内实际日期」比集合，把区间内的缺日列出来。
GAP_LOOKBACK = 20          # 回看多少个交易日

# ─────────────────────────── 类别 ───────────────────────────
CATEGORY_DAILY = "daily"
CATEGORY_PERIODIC = "periodic"
CATEGORY_STATIC = "static"
CATEGORY_EVENT = "event"
CATEGORY_INTERNAL = "internal"

#: 会参与报警的类别（唯一一类）
JUDGED_CATEGORY = CATEGORY_DAILY


# ─────────────────────────── 表清单（日期列 / 类别 / 阈值） ───────────────────────────
@dataclass(frozen=True)
class TableSpec:
    """一张被测表的巡检规格。

    :param table: 表名。
    :param date_col: 用于判新鲜度的日期列。
    :param category: 类别（daily / periodic / static / event / internal）。
    :param max_lag: 允许的最大滞后（交易日）；``None`` = 只展示不报警。
    :param note: 人读说明（为何只报不判等）。
    :param gap_note: 「表内缺口」段的附加说明（例如北向表在港股休市日天然无数据）。
    """

    table: str
    date_col: str
    category: str
    max_lag: int | None
    note: str = ""
    gap_note: str = ""


#: 日频表统一阈值 = 1 个交易日（允许当日尚未同步）；
#: 「按需触发」但**确属市场级日频**的表（industry_spot / lhb_daily / zt_pool_daily）放宽到 2。
#: ⚠️ ``stock_news`` 曾在此列，2026-10-12 已移出 daily（理由见其 TableSpec 的 note）。
_MAX_LAG_CORE = 1
_MAX_LAG_ONDEMAND = 2

TABLE_SPECS: tuple[TableSpec, ...] = (
    # ── daily（参与报警） ──
    TableSpec("daily_kline", "trade_date", CATEGORY_DAILY, _MAX_LAG_CORE,
              "日线主表（同时是交易日历来源）"),
    TableSpec("adjust_factor", "trade_date", CATEGORY_DAILY, _MAX_LAG_CORE, "复权因子"),
    TableSpec("index_daily", "trade_date", CATEGORY_DAILY, _MAX_LAG_CORE, "指数日线"),
    TableSpec("fund_flow_daily", "trade_date", CATEGORY_DAILY, _MAX_LAG_CORE, "资金流日频"),
    # ml_factor_cache 虽按 trade_date 存，但是**派生缓存**（按 (trade_date, version) 按需写入）；
    # 陈旧仅导致下次重算，不影响任何数据正确性 → 归 internal：只展示不报警（阈值恒不满足
    # 只会训练人忽略哨兵）。
    TableSpec("ml_factor_cache", "trade_date", CATEGORY_INTERNAL, None,
              "派生缓存（按 (trade_date, version) 按需写入），陈旧仅导致重算，不影响正确性"),
    TableSpec("signal_records", "signal_date", CATEGORY_DAILY, _MAX_LAG_CORE, "每日信号记录"),
    TableSpec("margin_data", "trade_date", CATEGORY_DAILY, _MAX_LAG_CORE, "两融数据"),
    TableSpec("northbound_flow", "trade_date", CATEGORY_DAILY, _MAX_LAG_CORE, "北向资金",
              "北向通道逢港股休市日无数据（实测 2026-10-19 重阳节：东财北向历史与 "
              "ak.stock_hsgt_hist_em 两路均无该日）⇒ 缺口须先核对港股通日历再判"),
    # 🔴 ``northbound_summary``（沪深港通当日市场汇总，4 行/日，PK=(trade_date, board)）由 ``7fd4dcb`` 拆出。
    #   归 **daily（参与报警）** 而非 static，依据是 ``docs/northbound_summary_plan.md`` §3.3⑤：
    #   ① 它的刷新链路是 ``sync_market_extras`` 的**独立** item「northbound_summary」（与 northbound
    #      item 分开、各自独立 API 调用与失败模式）⇒ 若静默失败会**无声变旧**，正需要报警类兜住；
    #   ② 它每交易日必刷新（2026-10-13 首次真实同步已落 4 行）⇒ 不会像 ``industry_spot`` 那样
    #      因 0 行把退出码永久钉在 4。
    #   ⚠️ 若将来把它改回 static（只展示），等于放弃「北向汇总链路静默停更」的唯一告警。
    TableSpec("northbound_summary", "trade_date", CATEGORY_DAILY, _MAX_LAG_CORE, "北向市场汇总",
              "同 northbound_flow：港股休市日（如 2026-10-19）陆股通关闭，当日本无数据"),
    TableSpec("lhb_daily", "trade_date", CATEGORY_DAILY, _MAX_LAG_ONDEMAND, "龙虎榜（按需触发）"),
    TableSpec("zt_pool_daily", "trade_date", CATEGORY_DAILY, _MAX_LAG_ONDEMAND, "涨停池（按需触发）"),
    # 🔴 ``stock_news`` 由 daily 改为 static（只展示不报警），2026-10-12 裁定。理由（全部实测）：
    #   它**不是市场级日频表**，而是「个股新闻**按需缓存**」—— 每日刷新的目标集合 = 表内
    #   **已有** symbol（``tools/sync_market_extras.py::_news_symbols``），覆盖范围随用户查过
    #   哪些票而变（实测全表仅 1 个 symbol：600000、52 行）。恰巧该票自 2026-09-30 起无公告
    #   ⇒ 每日刷新恒写 0 行 ⇒ lag 单调增长 ⇒ 旧配置下它**是 (8) 退出码 4 的唯一来源**
    #   （其余 10 张 daily 表全在阈内），于是「rc=4」不再表示「有新问题」——回归到
    #   ``fund_flow_daily_em`` / ``ml_factor_cache`` 归 internal 的同一理由：**狼来了会让
    #   真告警失敏**。
    #   ⚠️ 已知代价：非 daily 类别**不算 lag**（显示 ``-``），故本表滞后**数字**不再展示，
    #   只显示最新业务日期。若将来要恢复该数字，应新增「低优先展示类」，
    #   **不要**把它放回 daily（放回去 = 退出码重新被钉死在 4）。
    TableSpec("stock_news", "pub_date", CATEGORY_STATIC, None,
              "个股新闻按需缓存（刷新集合 = 表内已有 symbol，非市场级日频表；停更≠系统故障）"),
    TableSpec("industry_spot", "snapshot_date", CATEGORY_DAILY, _MAX_LAG_ONDEMAND, "行业快照（按需触发）"),
    # ── periodic（只展示不报警） ──
    TableSpec("financial_data", "report_period", CATEGORY_PERIODIC, None,
              "定期财报：report_period 为季度末（VARCHAR YYYYMMDD）"),
    TableSpec("stock_profitability", "report_date", CATEGORY_PERIODIC, None,
              "定期盈利能力：report_date 为季度末（VARCHAR YYYYMMDD）"),
    # ── static（只展示不报警） ──
    TableSpec("industry_stocks", "updated_at", CATEGORY_STATIC, None, "静态维度表（爬虫按需写入）"),
    # 🔴 ``industry_class_pit`` 归 **static（只展示不报警）**：它是「历史重建表」——
    #   申万 start_date 口径的行业分类时点快照，供回测做 PIT 还原（见 data/industry_db.py /
    #   batch_backtest.py 的前视修复）。重建由人工/回填驱动，无「每交易日必刷新」语义 →
    #   **停更≠系统故障**，归 daily 会因 0 行/停更把退出码永久钉在 4（狼来了让真告警失敏）。
    TableSpec("industry_class_pit", "start_date", CATEGORY_STATIC, None,
              "行业分类 PIT（申万 start_date 口径）：历史重建表，停更≠故障"),
    TableSpec("stock_info", "updated_at", CATEGORY_STATIC, None,
              "股票基本信息（listed_date 是上市日，判不了新鲜度）"),
    TableSpec("watchlist", "added_at", CATEGORY_STATIC, None, "用户自选（用户数据，不判）"),
    TableSpec("trade_ledger", "trade_date", CATEGORY_STATIC, None,
              "交易台账（用户纸面/实盘数据，类比 watchlist）。日期列取 trade_date（实际成交日 = "
              "台账最新真实事件）：每日链路 (6) 跑 gen_daily_orders.py **不带 --commit**，只自动结算"
              "上一批 PENDING（写 trade_date）；新计划须人工 --commit 才落库（写 plan_date）→ "
              "更新由用户交易活动驱动，停更≠系统故障，故归 static 只展示不报警"),
    # ── event（只展示不报警） ──
    TableSpec("xdxr_event", "ex_date", CATEGORY_EVENT, None,
              "除权除息事件：ex_date 为（含未来的）除权日，用 max 判新鲜度会完全错；"
              "本表无 updated_at 列，故只报不判"),
    TableSpec("xdxr_calibration", "ex_date", CATEGORY_EVENT, None,
              "除权校准：同 xdxr_event，ex_date 非「数据新鲜度」语义，只报不判"),
    # ── internal（只展示不报警） ──
    TableSpec("qfq_state", "updated_at", CATEGORY_INTERNAL, None, "前复权水位线（内部状态），只报不判"),
    TableSpec("qfq_backfill_log", "done_at", CATEGORY_INTERNAL, None, "前复权回填日志（内部），只报不判"),
    TableSpec("fund_flow_daily_em", "trade_date", CATEGORY_INTERNAL, None,
              "东财一次性回填源（tools/backfill_fund_flow_em.py 需人工手动跑）：无常驻更新链路，"
              "0 行属常态（当前 0 行），且未进任何因子链路（data/factors.py 零引用）→ 陈旧/为空"
              "不影响正确性（类比 ml_factor_cache）。归 internal 只展示不报警 —— 若归 daily，"
              "0 行会恒判 no_data → violation，把退出码永久钉在 4（狼来了会让真告警失敏）"),
    TableSpec("fund_flow_daily_tx", "trade_date", CATEGORY_INTERNAL, None,
              "腾讯源一次性回填（tools/backfill_fund_flow_tx.py）：同样无常驻更新链路，"
              "且未进任何因子链路 → 归 internal 只展示不报警（理由与 em 表完全一致）。"
              "🔴 三张资金流表严禁 join/union：同花顺/东财/腾讯对「主力」与分档的定义不同"),
    TableSpec("mf_strength_daily", "trade_date", CATEGORY_INTERNAL, None,
              "主力资金强度的预计算窄表（5 日累计 main_net/amount）：由 fund_flow_daily_tx "
              "派生，无独立更新链路，且仅服务 daily_picks 的可选过滤器（--mf，默认关）"
              "→ 归 internal 只展示不报警。🔴 它是派生物，源头停更时它必然一起停，"
              "单独报警只会制造重复噪音"),
)


# ─────────────────────────── 异常 ───────────────────────────
class DatabaseUnavailableError(Exception):
    """库无法只读打开（被应用独占 / 文件缺失 / 损坏）。"""


# 库被独占时的错误文案特征（DuckDB 单写者模型 / Windows 文件锁）
_LOCK_HINTS = (
    "could not set lock",
    "conflicting lock",
    "being used by another process",
    "winerror 32",
    "the process cannot access the file",
    "另一个程序正在使用此文件",
    "cannot open file",
    "lock on file",
)

#: 「同进程已有不同配置的连接」——**不是**锁，别按锁处理。
#: DuckDB 原文：Can't open a connection to same database file with a different
#: configuration than existing connections.
#: 成因：``data/database.get_connection()`` 是进程级单例，恒以 read_only=False
#: 打开；Streamlit 开着时本进程已握着它，此时再开 read_only=True 必撞这条。
#: 🔴 处置不是"稍后重试"（重试一万次也一样），而是**复用那个既有连接**。
_CONFIG_CONFLICT_HINTS = ("different configuration",)


# ─────────────────────────── 纯函数（可证伪的核心逻辑） ───────────────────────────

def choose_base_date(trading_days):
    """基准日 = 交易日历（``daily_kline`` 去重 ``trade_date``）中**最后一个**交易日。

    🔴 这是本工具的**铁律**：基准日必须来自**库内交易日历**，**绝不能用** ``date.today()``。
    否则国庆 / 春节长假期间，全部日频表都会被误判「超期」，假警报让哨兵彻底失效。

    :param trading_days: 升序排列的交易日列表（``datetime.date``）；可为空。
    :return: 最后交易日；日历为空时返回 ``None``。
    """
    if not trading_days:
        return None
    return trading_days[-1]


def _latest_le_position(trading_days, day):
    """在**升序** ``trading_days`` 中返回满足 ``trading_days[i] <= day`` 的最大下标 ``i``。

    :return: 最大下标；若 ``day`` 早于整个日历（无任何元素 ``<= day``）→ ``-1``。
    """
    lo, hi = 0, len(trading_days) - 1
    pos = -1
    while lo <= hi:
        mid = (lo + hi) // 2
        if trading_days[mid] <= day:
            pos = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return pos


def compute_lag(trading_days, base_date, last_date):
    """按**交易日**计算 ``last_date`` 相对 ``base_date`` 的滞后。

    语义（严格）：
      * ``last_date is None`` / ``base_date is None`` / 日历为空 → ``None``（无法判定）。
      * ``last_date == base_date`` → ``0``。
      * ``last_date`` 早 N 个交易日 → ``N``。
      * ``last_date`` 落在**非交易日**（如周末/假期）→ 取 ``<= last_date`` 的最大位置
        （即「最近一个不晚于它的交易日」）。
      * ``last_date`` 早于**整个**日历 → 取日历首日位置 0（滞后 = 基准日在日历中的下标），
        使「极老数据」被判为显著超期；调用方另行标记。

    :param trading_days: 升序交易日列表（``datetime.date``）。
    :param base_date: 基准交易日（应取自 :func:`choose_base_date`）。
    :param last_date: 某表的最新业务日期（``datetime.date`` 或 ``None``）。
    :return: 交易日滞后（``int >= 0``）或 ``None``。
    """
    if last_date is None or base_date is None or not trading_days:
        return None
    base_pos = _latest_le_position(trading_days, base_date)
    if base_pos < 0:
        return None                      # 基准日早于整个日历 → 无法判定
    last_pos = _latest_le_position(trading_days, last_date)
    if last_pos < 0:
        last_pos = 0                     # 早于整个日历 → 取 0 兜底（调用方标记）
    return base_pos - last_pos


def evaluate_freshness(rows):
    """给每行标注 ``status`` 与 ``is_violation``（**纯函数**，不碰库、不联网）。

    判定规则：
      * 非 ``daily`` 类别 → ``status="info"``，``is_violation=False``（只展示不报警）。
      * ``daily`` 且 ``lag is None``（无数据）→ ``status="no_data"``，``is_violation=True``。
      * ``daily`` 且 ``lag <= max_lag`` → ``status="ok"``，``is_violation=False``。
      * 否则 → ``status="stale"``，``is_violation=True``。

    :param rows: 行字典列表，每行含 ``table/date_col/category/last_value/lag/max_lag/note``。
    :return: 新的行字典列表（浅拷贝 + 追加 ``status`` / ``is_violation``），不改动入参。
    """
    out = []
    for r in rows:
        r = dict(r)
        category = r.get("category")
        lag = r.get("lag")
        max_lag = r.get("max_lag")
        if category != JUDGED_CATEGORY:
            r["status"] = "info"
            r["is_violation"] = False
        elif lag is None:
            r["status"] = "no_data"
            r["is_violation"] = True
        elif max_lag is not None and lag <= max_lag:
            r["status"] = "ok"
            r["is_violation"] = False
        else:
            r["status"] = "stale"
            r["is_violation"] = True
        out.append(r)
    return out


def collect_violations(rows):
    """从已评估的行中筛出 violations（``is_violation`` 为真），按滞后降序。"""
    bad = [r for r in rows if r.get("is_violation")]
    return sorted(bad, key=lambda r: (r.get("lag") if r.get("lag") is not None else 10 ** 9),
                  reverse=True)


def evaluate_exit_code(rows):
    """按评估结果决定退出码：有 violation → ``EXIT_STALE``，否则 ``EXIT_OK``。"""
    return EXIT_STALE if any(r.get("is_violation") for r in rows) else EXIT_OK


# ─────────────────────────── 日期解析 ───────────────────────────

def parse_date_value(value):
    """把库里的日期值规整为 ``datetime.date``（无法解析返回 ``None``）。

    兼容：``date`` / ``datetime`` / ``"YYYYMMDD"``（financial_data.report_period 等
    VARCHAR 列）/ ``"YYYY-MM-DD"`` / ``"YYYY-MM-DD HH:MM:SS"``。
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    for fmt in ("%Y%m%d", "%Y-%m-%d", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


# ─────────────────────────── 只读访问 ───────────────────────────

def _connect_readonly(db_path):
    """以 ``read_only=True`` 打开库；被独占 / 缺失 / 损坏 → :class:`DatabaseUnavailableError`。"""
    import duckdb

    path = Path(db_path)
    if not path.exists():
        raise DatabaseUnavailableError(f"数据库文件不存在：{path}")
    try:
        return duckdb.connect(str(path), read_only=True)
    except Exception as exc:  # noqa: BLE001 - 需区分锁异常与其它，下方统一转自定义异常
        msg = str(exc).lower()
        if any(hint in msg for hint in _LOCK_HINTS):
            raise DatabaseUnavailableError(
                f"数据库被其它进程独占（应用可能正在运行）：{exc}") from exc
        raise DatabaseUnavailableError(f"无法只读打开数据库：{exc}") from exc


def _same_file(a, b) -> bool:
    r"""判断两个路径是否指向同一文件。

    🔴 不用纯字符串比较：Windows 下 ``resolve()`` 可能带 ``\\?\`` 前缀，
    与归一化路径不相等（曾因此绕过「副本==源库」护栏）。``samefile`` 兜底。
    """
    try:
        return os.path.samefile(str(a), str(b))
    except OSError:
        return (os.path.normcase(os.path.realpath(str(a)))
                == os.path.normcase(os.path.realpath(str(b))))


def _reuse_app_connection(db_path):
    """复用应用进程内**已有**的连接（Streamlit 场景）；不可复用返回 ``None``。

    只在「目标路径 == 应用正在用的库」时才复用 —— 绝不为了巡检去新建/创建库。
    """
    try:
        import config
        if not _same_file(db_path, config.DB_PATH):
            return None
        from data.database import get_connection
        return get_connection()
    except Exception:  # noqa: BLE001 - 复用失败就走原异常，不影响调用方语义
        return None


def _list_tables(con):
    """返回库内表名集合。"""
    rows = con.execute(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema='main'").fetchall()
    return {r[0] for r in rows}


def load_trading_days(con):
    """从 ``daily_kline`` 读取升序去重交易日历。"""
    rows = con.execute(
        "SELECT DISTINCT trade_date FROM daily_kline "
        "WHERE trade_date IS NOT NULL ORDER BY trade_date").fetchall()
    return [r[0] for r in rows if isinstance(r[0], date)]


def find_off_calendar_dates(con, table: str = "fund_flow_daily"):
    """找出 ``table`` 中**落在非交易日**的日期（即不在 ``daily_kline`` 日历内的日期）。

    🔴 与新鲜度基准日同源：交易日历**只**取自库内 ``daily_kline``（:func:`load_trading_days`），
    **不使用** ``date.today()`` / wall-clock —— 否则假期会误判。本函数是「快照被写到周末 /
    节假日」这类脏数据的**只读哨兵**：它不修复、不删除，只如实报出「哪些日期不该存在」。

    :param con: 已打开的 DuckDB 连接（只读即可）。
    :param table: 待检表名（须有 ``trade_date`` 列）。
    :return: ``[(datetime.date, row_count), ...]``，按日期升序；表不存在 / 无数据 / 日历为空 → ``[]``。
    """
    trading_days = load_trading_days(con)
    if not trading_days:
        # 没有任何日历基准 → 无法判定「非交易日」，宁可空报也不误杀全部日期。
        return []
    calendar = set(trading_days)
    try:
        rows = con.execute(
            f'SELECT trade_date, COUNT(*) FROM "{table}" '
            "WHERE trade_date IS NOT NULL "
            "GROUP BY trade_date ORDER BY trade_date").fetchall()
    except Exception:  # noqa: BLE001 - 表/列缺失时按「无脏数据」处理
        return []
    off = []
    for value, count in rows:
        day = parse_date_value(value)
        if day is not None and day not in calendar:
            off.append((day, int(count)))
    return off


def find_stale_snapshot_days(con, table: str = "fund_flow_daily") -> list[dict]:
    """找出 ``table`` 中「整日与前一交易日完全相同」的陈旧副本（守卫(d) 的只读镜像）。

    🔴 与守卫(d) 同源：判定口径完全一致（同 7 个值字段、同 ``0.90`` 阈值、同 ``100`` 最小
    可比数，见本模块顶部常量）。这是「同花顺盘后未刷新、整日原样返回上一交易日数据」这类
    脏写入的**只读哨兵**：它不修复、不删除，只如实报出「哪些日期是前一日的整日拷贝」。

    🔴 交易日历**取自表自身**（``DISTINCT trade_date`` 前推一位），**不使用** ``date.today()``
    / wall-clock —— 与 :func:`find_off_calendar_dates` 同规矩（不许破坏 ``tests/test_data_freshness.py``
    里「源码不得出现 ``.today()``」的 AST 守卫）。

    :param con: 已打开的 DuckDB 连接（只读即可）。
    :param table: 待检表名（须有 ``trade_date`` / ``symbol`` 与 7 个值字段）。
    :return: ``[{"date": <iso str>, "prev": <iso str>, "compared": int,
             "identical": int, "frac": float}, ...]``，按日期升序；
             表 / 列缺失 → ``[]``（按「无陈旧副本」处理，不误报）。
    """
    cols_sql = " AND ".join(
        f'a."{c}" IS NOT DISTINCT FROM b."{c}"' for c in STALE_COMPARE_COLS)
    sql = (
        f'WITH d AS (SELECT DISTINCT trade_date FROM "{table}" WHERE trade_date IS NOT NULL), '
        "p AS (SELECT trade_date AS cur, lag(trade_date) OVER (ORDER BY trade_date) AS prev "
        "FROM d) "
        "SELECT p.cur, p.prev, count(*) AS compared, "
        f"sum(CASE WHEN {cols_sql} THEN 1 ELSE 0 END) AS identical "
        f'FROM p JOIN "{table}" a ON a.trade_date = p.cur '
        f'JOIN "{table}" b ON b.trade_date = p.prev AND b.symbol = a.symbol '
        "WHERE p.prev IS NOT NULL "
        "GROUP BY p.cur, p.prev ORDER BY p.cur")
    try:
        rows = con.execute(sql).fetchall()
    except Exception:  # noqa: BLE001 - 表/列缺失时按「无陈旧副本」处理
        return []
    findings = []
    for cur, prev, compared, identical in rows:
        compared = int(compared)
        identical = int(identical)
        if compared < STALE_MIN_COMPARABLE:
            continue
        frac = identical / compared
        if frac >= STALE_IDENTICAL_FRACTION:
            findings.append({
                "date": str(cur)[:10],
                "prev": str(prev)[:10],
                "compared": compared,
                "identical": identical,
                "frac": frac,
            })
    return findings


def find_internal_gaps(con, spec, trading_days, lookback: int = GAP_LOOKBACK) -> list[date]:
    """某表在最近 ``lookback`` 个交易日窗口内、**自身区间内**缺失的交易日。

    为什么只查「区间内」：
    * 表的第一天之前没有数据是正常的（尚未开始采集，如 fund_flow_daily 从 9 月才有）；
    * 尾部落后由 ``lag`` 负责（阈值本来就要容忍 T+1 发布的表，如 margin_data）。
    这里要抓的是**中间的空洞** —— 它既不在 lag 里，也没有任何其它哨兵覆盖。

    只对 ``daily`` 类做（``periodic`` 是季报，跟交易日历没有可比性）。
    """
    if not trading_days or spec.category != CATEGORY_DAILY:
        return []
    window = trading_days[-lookback:]
    try:
        lo, hi = con.execute(
            f'SELECT min("{spec.date_col}"), max("{spec.date_col}") '
            f'FROM "{spec.table}"').fetchone()
        got = con.execute(
            f'SELECT DISTINCT "{spec.date_col}" FROM "{spec.table}" '
            f'WHERE "{spec.date_col}" >= ? AND "{spec.date_col}" <= ?',
            [window[0], window[-1]]).fetchall()
    except Exception:  # noqa: BLE001 - 表/列缺失/类型不兼容 ⇒ 无法审计该表
        return []
    lo_d, hi_d = parse_date_value(lo), parse_date_value(hi)
    if lo_d is None or hi_d is None:
        return []
    have = {d for d in (parse_date_value(r[0]) for r in got) if d is not None}
    return [d for d in window if lo_d <= d <= hi_d and d not in have]


def _read_last(con, spec):
    """读取某表 ``spec.date_col`` 的 max 值；表/列不存在返回 ``None``。"""
    try:
        row = con.execute(f'SELECT max("{spec.date_col}") FROM "{spec.table}"').fetchone()
    except Exception:  # noqa: BLE001 - 列/表缺失时按「无数据」处理
        return None
    return row[0] if row else None


def _build_row(spec, last_value, trading_days):
    """把单表读数整理成一行巡检结果字典。"""
    last = parse_date_value(last_value)
    note = spec.note
    if spec.category in (CATEGORY_DAILY, CATEGORY_PERIODIC):
        lag = compute_lag(trading_days, choose_base_date(trading_days), last)
        if last is not None and trading_days and last < trading_days[0]:
            note = (note + " " if note else "") + "（早于交易日历首日，滞后按日历首日计）"
    else:
        lag = None
    return {
        "table": spec.table,
        "date_col": spec.date_col,
        "category": spec.category,
        "last_value": last.isoformat() if last is not None else None,
        "lag": lag,
        "max_lag": spec.max_lag,
        "note": note,
    }


def inspect_db(db_path=None, con=None):
    """对指定库做一次新鲜度巡检，返回完整结果 dict（**只读**）。

    :param db_path: DuckDB 文件路径（``con`` 为 ``None`` 时必填）。
    :param con: 复用调用方**已有**的连接（Streamlit 里必传 —— 同进程再开
        一个不同配置的连接会被 DuckDB 拒绝，见 :data:`_CONFIG_CONFLICT_HINTS`）。
        传入时**不关闭**它，生命周期归调用方。
    :return: ``{db, checked_at, base_date, n_trading_days, calendar_first, calendar_last,
             rows, violations, off_calendar, stale_snapshot, gaps, exit_code, summary}``。
    :raises DatabaseUnavailableError: 库缺失 / 被独占 / 损坏。
    """
    own = con is None
    if db_path is None:
        db_path = _default_db()
    if own:
        try:
            con = _connect_readonly(db_path)
        except DatabaseUnavailableError as exc:
            # 「同进程不同配置」不是锁：重试无意义，复用应用连接才是正解。
            if not any(h in str(exc).lower() for h in _CONFIG_CONFLICT_HINTS):
                raise
            con = _reuse_app_connection(db_path)
            if con is None:
                raise
    try:
        trading_days = load_trading_days(con)
        existing = _list_tables(con)
        raw_rows = []
        for spec in TABLE_SPECS:
            if spec.table not in existing:
                row = {"table": spec.table, "date_col": spec.date_col,
                       "category": spec.category, "last_value": None,
                       "lag": None, "max_lag": spec.max_lag,
                       "note": (spec.note + " " if spec.note else "") + "（表不存在）"}
            else:
                row = _build_row(spec, _read_last(con, spec), trading_days)
            raw_rows.append(row)
        # 只读哨兵：fund_flow_daily 是否被写入了非交易日（不在 daily_kline 日历内的日期）。
        off_calendar = find_off_calendar_dates(con)
        # 只读哨兵：fund_flow_daily 是否存在「整日与前一交易日完全相同」的陈旧副本（守卫(d) 镜像）。
        stale_snapshot = find_stale_snapshot_days(con)
        # 只读哨兵：daily 类表的**表内缺口**（区间内缺日）—— lag 看不见这类洞。
        gaps = []
        for spec in TABLE_SPECS:
            if spec.table not in existing:
                continue
            missing = find_internal_gaps(con, spec, trading_days)
            if missing:
                gaps.append({"table": spec.table,
                             "missing": [d.isoformat() for d in missing],
                             "note": spec.gap_note})
    finally:
        if own:                      # 复用调用方连接时不得替你关掉
            con.close()

    base = choose_base_date(trading_days)
    rows = evaluate_freshness(raw_rows)
    violations = collect_violations(rows)
    exit_code = evaluate_exit_code(rows)
    if off_calendar:                    # 非交易日脏数据 → 同样需人工关注（沿用 EXIT_STALE=4）
        exit_code = EXIT_STALE
    if stale_snapshot:                  # 整日陈旧副本 → 同样需人工关注（沿用 EXIT_STALE=4）
        exit_code = EXIT_STALE
    return {
        "db": str(db_path),
        "checked_at": datetime.now().isoformat(timespec="seconds"),
        "base_date": base.isoformat() if base is not None else None,
        "n_trading_days": len(trading_days),
        "calendar_first": trading_days[0].isoformat() if trading_days else None,
        "calendar_last": trading_days[-1].isoformat() if trading_days else None,
        "rows": rows,
        "violations": [{"table": v["table"], "lag": v["lag"], "max_lag": v["max_lag"]}
                       for v in violations],
        "off_calendar": [{"date": d.isoformat(), "rows": n} for d, n in off_calendar],
        "stale_snapshot": stale_snapshot,
        "gaps": gaps,
        "exit_code": exit_code,
        "summary": {
            "n_tables": len(rows),
            "n_violations": len(violations),
            "n_off_calendar": len(off_calendar),
            "n_stale_snapshot": len(stale_snapshot),
            "n_gap_tables": len(gaps),
            "n_gap_days": sum(len(g["missing"]) for g in gaps),
            "n_ok": sum(1 for r in rows if r["status"] == "ok"),
            "n_info": sum(1 for r in rows if r["status"] == "info"),
            "n_no_data": sum(1 for r in rows if r["status"] == "no_data"),
        },
    }


# ─────────────────────────── 输出 ───────────────────────────

_STATUS_LABEL = {
    "ok": "✅ 正常",
    "stale": "⚠️ 超期",
    "no_data": "⛔ 无数据",
    "info": "·  仅展示",
}


def status_label(status):
    """把内部状态码映射为人读标签（UI 与 CLI 共用）。"""
    return _STATUS_LABEL.get(status, status)


def _fmt(value):
    """把 ``None`` 渲染为 ``-``。"""
    return "-" if value is None else str(value)


def print_report(report):
    """打印人读表（全部登记表的 表名 / 日期列 / 最新值 / lag / 阈值 / 状态）。"""
    print("=== 数据新鲜度巡检（基准日 = 库内最新交易日）===")
    print(f"  数据库     : {report['db']}")
    print(f"  巡检时间   : {report['checked_at']}")
    print(f"  基准交易日 : {report['base_date']}（基于 {report['n_trading_days']} 个交易日，"
          f"{report['calendar_first']} ~ {report['calendar_last']}）")
    print("  说明       : 基准日取自 daily_kline 最新交易日，滞后按【交易日】计，长假不误报。")
    print()
    header = f"{'表名':<22}{'日期列':<15}{'最新业务日期':<15}{'lag(交易日)':>11}{'阈值':>7}  状态"
    print(header)
    print("-" * len(header))
    for r in report["rows"]:
        lag = "-" if r["lag"] is None else str(r["lag"])
        thr = "-" if r["max_lag"] is None else str(r["max_lag"])
        print(f"{r['table']:<22}{r['date_col']:<15}{_fmt(r['last_value']):<15}"
              f"{lag:>11}{thr:>7}  {status_label(r['status'])}")
    print()
    s = report["summary"]
    print(f"  汇总：共 {s['n_tables']} 表；正常 {s['n_ok']}，超期 {s['n_violations']}，"
          f"仅展示 {s['n_info']}")
    off = report.get("off_calendar") or []
    if off:
        total_rows = sum(o["rows"] for o in off)
        print(f"  ⛔ 非交易日脏数据（fund_flow_daily 落在 daily_kline 日历外）："
              f"{len(off)} 个日期，合计 {total_rows} 行")
        for o in off:
            print(f"     - {o['date']}: {o['rows']} 行（该日不在交易日历内）")
    stale = report.get("stale_snapshot") or []
    if stale:
        total_stale = sum(s["identical"] for s in stale)
        print(f"  ⛔ 陈旧资金流快照（整日与前一交易日重复）："
              f"{len(stale)} 个日期，合计 {total_stale} 行")
        for s in stale:
            print(f"     - {s['date']} ← {s['prev']} "
                  f"({s['identical']}/{s['compared']}, {s['frac'] * 100:.2f}%)")
    gaps = report.get("gaps") or []
    print(f"  表内缺口（最近 {GAP_LOOKBACK} 个交易日、各表自有区间内的空洞；"
          f"仅展示，不影响退出码）：")
    if gaps:
        for g in gaps:
            shown = ", ".join(g["missing"][:5])
            more = "" if len(g["missing"]) <= 5 else f" …共 {len(g['missing'])} 天"
            note = f"\n         ⓘ {g['note']}" if g.get("note") else ""
            print(f"     - {g['table']}: 缺 {len(g['missing'])} 天 → {shown}{more}{note}")
    else:
        print("     无")
    if report["violations"] or off or stale:
        if report["violations"]:
            print("  ⚠️ 超期表（daily 类）：")
            for v in report["violations"]:
                print(f"     - {v['table']}: lag={v['lag']} > 阈值 {v['max_lag']}")
        print(f"  结论：退出码 {report['exit_code']}（需要人工关注）")
    else:
        hint = ("（⚠️ 上面列出的表内缺口不影响退出码，但会让该表历史出现空洞，"
                "需人工确认是否漏跑某步）") if gaps else ""
        print("  结论：全部 daily 表在阈内，且无落在非交易日的行、无整日陈旧副本。"
              f"退出码 0（健康）{hint}")


# ─────────────────────────── CLI ───────────────────────────

def _default_db():
    """默认库路径（延迟导入 config，避免无库环境 import 期副作用）。"""
    try:
        import config
        return Path(config.DB_PATH)
    except Exception:  # noqa: BLE001 - 极端环境下退化到约定路径
        return _ROOT / "data_cache" / "stock_system.duckdb"


def main(argv=None) -> int:
    """CLI 入口：返回 0（全部在阈内）或 4（有 daily 表超期 / 库无法只读打开）。"""
    ap = argparse.ArgumentParser(
        description="数据新鲜度巡检（只读）——基准日取库内最新交易日，滞后按交易日计")
    ap.add_argument("--db", default="",
                    help="体检指定库文件（默认使用生产库 config.DB_PATH）")
    ap.add_argument("--json", action="store_true",
                    help="以 JSON 输出完整结果（机器可读）")
    ap.add_argument("--list", action="store_true",
                    help="以人读表格输出（默认行为，保留本开关以显式表达）")
    args = ap.parse_args(argv)

    # 保证 stdout（含 --json）在任何 Windows 代码页下都按 UTF-8 输出，中文不花屏。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):     # 非文本流 / 已重定向
            pass

    db_path = Path(args.db) if args.db else _default_db()

    try:
        report = inspect_db(db_path)
    except DatabaseUnavailableError as exc:
        print(f"⚠️ 无法体检：{exc}", file=sys.stderr)
        print("   （应用可能正在运行并独占该库；请关闭后重试。本工具只读，不写库。）",
              file=sys.stderr)
        return EXIT_STALE

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    else:
        print_report(report)
    return report["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
