"""一次性串行刷新「只靠人手点 UI 页面才更新」的市场附件表（每日链路调用）。

问题背景
--------
下列 7 张表的**唯一刷新入口**是「用户手动打开某个 UI 页面」：没人点就永远不更新。
实测（基准 = 库内最新交易日 2026-10-09）库内最新值：

    northbound_flow  2026-08-06     margin_data  2026-09-24
    lhb_daily        2026-09-30     industry_spot 2026-09-28
    stock_news       2026-09-18     northbound_summary （新表，随本工具每交易日刷新）
    zt_pool_daily    2026-10-12（2026-10-17 实测，lag=4 超阈值 2）

而上游数据源全部活着。本工具把「点 UI 才更新」变成「命令行一次性串行刷新」，
供 ``sync_daily.bat`` 以**非阻断**方式调用。

设计要点
--------
* **串行**刷新，**每项独立 try/except**：某一项失败不中断其余项。
* 每项完成后打印一行：``表名 | pre=<MAX> | post=<MAX> | written=<n|n/a> | <s>s | OK|SKIP|FAIL(原因)``。
* ``--only`` 只跑指定项；``--dry-run`` 只取数不写库；``--db`` 覆盖 ``data.database.DB_PATH``。
* 🔴 一切 DataFrame 操作**按列名**，绝不按位置/序号（仓库守卫 ``tests/test_no_positional_insert.py``）。
* 🔴 幂等：底层 ``insert_*`` 均为「去重追加 / upsert」，同一天重复跑不产生重复行。
* 🔴 退出码：全部成功（含合法 skip）→ ``0``；任一项失败 → ``4``（语义 =「需人工关注」）。

非交易日行为
------------
参照 ``data/fund_flow.py::decide_snapshot_write`` 的范式：**归属日 = 库内最新交易日**
（``daily_kline.MAX(trade_date)``），不是 wall-clock。

* ``industry_spot`` 的日期**由 wall-clock 决定**（``industry.fetch_industry_spot`` 的
  ``date.today()``）→ 非交易日跑会写出「非交易日快照」。故本工具对该项加守卫：
  ``date.today() != base_date`` 时 **不调用、直接 skip**（不算失败）。
* ``lhb_daily`` 已改为**逐日回补**（``_run_lhb``，日期取自 ``daily_kline`` 交易日历，
  而非 wall-clock 单日），故**不再**加上述守卫：非交易日也应继续回补
  （周末可补到周五漏掉的当日数据）。
* ``zt_pool_daily`` 同款**逐日回补**（``_run_zt_pool``，只补 ``pool_type='zt'``）：
  上游 ``zt`` / ``previous`` 支持 date 参数，``strong`` / ``broken`` **没有** date 参数
  （只能取当天）→ 不参与历史回补；``previous`` 可由 ``zt`` + ``daily_kline`` 推导，不落库。
* ``northbound_flow`` / ``northbound_summary`` / ``margin_data`` / ``stock_news`` 的日期来自
  数据源（真实交易日）→ 无此风险。
* 若某项跑完「一行没写、MAX 日期也没前进」→ 记为 ``SKIP``（理由「无新数据」），不算失败。

为什么 dry-run 真的不写一行
---------------------------
6 个 fetcher 都在**函数体内** ``from data.database import insert_xxx``，因此在
``data.database`` 模块属性上替换 ``insert_*`` 即可被 fetcher 读到。``--dry-run`` 时把
7 个 ``insert_*`` 换成不落库的记录桩（并返回 0）；真实模式下换成「调用原函数 + 记录返回行数」
的包装器，从而顺带拿到「本次写入行数」。
"""
from __future__ import annotations

import argparse
import logging
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

logger = logging.getLogger(__name__)

EXIT_OK = 0        # 全部成功（含合法 skip）
EXIT_USAGE = 2     # 参数错误（未知 --only / --db 不存在）
EXIT_FAILED = 4    # 有任一项失败（= 需人工关注）

# 会被包装/计数的写库函数（fetcher 在函数体内按名 import，故替换模块属性即可生效）。
_INSERT_FNS = (
    "insert_northbound_flow",
    "insert_northbound_summary",
    "insert_margin_data",
    "insert_lhb_daily",
    "insert_industry_spot",
    "insert_stock_news",
    "insert_industry_stocks",
    "insert_zt_pool",
)


# ────────────────────────── 每项的 fetch 动作 ──────────────────────────
# 这些函数在**调用时**才解析 ``data.<mod>`` 的属性，保证测试可 monkeypatch。

def _run_northbound(base_date: str | None, today: str) -> object:
    import data.northbound as m
    return m.fetch_northbound_flow(force_refresh=True)


def _run_northbound_summary(base_date: str | None, today: str) -> object:
    import data.northbound as m
    # 🔴 必须 force_refresh=True：否则 fetch_northbound_summary 的「DB 新鲜即返回」判据会
    #    让本项**不重抓**，报告因而误判 SKIP（而实际期望是每交易日重抓一次）。
    return m.fetch_northbound_summary(force_refresh=True)


#: ``margin_data`` 单次回补最多向上游发起的交易日数（与 lhb / zt_pool 同口径，防横扫）。
_MARGIN_BACKFILL_MAX_DAYS = 30


def _run_margin(base_date: str | None, today: str) -> object:
    """按交易日**逐日回补** ``margin_data`` 缺口（交易所官方源，方案 A 口径）。

    为什么不再用 ``data.margin.get_margin_market()``
    ------------------------------------------------
    它走 akshare ``macro_china_market_margin_sh/sz``，底层是**金十数据**的
    ``cdn.jin10.com/data_center/reports/fs_1.json``。实测（2026-11-23）该文件
    **最新只到 2026-11-05**，于是 ``margin_data`` 静默缺 11-06~11-20 共 11 个交易日；
    而本步骤是**非阻断**的 ⇒ 整条链照样 ``exit 0``，13 天无人发现。
    改走交易所官方接口（``data.margin_official``），并沿用 lhb 的「缺失集合」规则自愈。

    规则（与 ``_run_lhb`` 同构）::

        recent   = 日历[-_MARGIN_BACKFILL_MAX_DAYS:]     # 日历取自 daily_kline
        existing = margin_data 已有 trade_date 集合
        todo     = [d for d in recent if d not in existing]

    * 表为空 / 有历史空洞 → 只补窗口内缺失日；
    * ``todo`` 为空 → **零上游请求**，直接返回空列表。

    🔴 写库必须走 ``dbmod.insert_margin_data``（模块属性），才能被
    ``install_insert_recorders`` 的包装器拦截 —— 否则 ``--dry-run`` 会真的落库。
    """
    import data.database as dbmod
    import data.margin_official as mo

    conn = dbmod.get_connection(read_only=True)
    try:
        rows = conn.execute(
            "SELECT DISTINCT trade_date FROM daily_kline "
            "WHERE trade_date IS NOT NULL ORDER BY trade_date").fetchall()
        calendar = [r[0] for r in rows if r[0] is not None]
        existing = {r[0] for r in conn.execute(
            "SELECT DISTINCT trade_date FROM margin_data").fetchall()
            if r[0] is not None}
    finally:
        conn.close()

    recent = calendar[-_MARGIN_BACKFILL_MAX_DAYS:]
    todo = [d for d in recent if d not in existing]
    if not todo:
        return []

    df, failed = mo.build_rows([d.isoformat() for d in todo], verbose=False)
    if not df.empty:
        dbmod.insert_margin_data(df)        # 🔴 走模块属性以被 dry-run 包装器拦截
    for d in failed:
        logger.warning("两融回补单日失败 date=%s", d)
    return [{"date": d.isoformat(), "rows": 0 if df.empty else int(len(df))} for d in todo]


#: 单次回补最多向上游发起的请求数（= 最多补的交易日数）。
#: 理由：一次运行最多 30 次上游请求，防止「表为空 / 历史超长」时横扫；历史空洞
#: **只补窗口内的**，更早的空洞不追（要追另开专门的回填脚本）。
_LHB_BACKFILL_MAX_DAYS = 30


def _run_lhb(base_date: str | None, today: str) -> object:
    """按交易日**逐日回补** lhb_daily（只补最近 ``_LHB_BACKFILL_MAX_DAYS`` 个交易日窗口内的缺失日）。

    为什么必须回补：龙虎榜盘后才发布，18:00 跑计划任务时**当日页常为空**
    （akshare KeyError → 空表）。若只取 today，该日将**永久缺失**（次日只取次日）——
    实测库内已有 7 个交易日缺口（09-21/22/23/24、09-29、10-08、10-12）。

    🔴 单条统一规则，同时兜住「表为空」与「历史有空洞」两种情形：

        recent   = 日历[-_LHB_BACKFILL_MAX_DAYS:]        # 只看最近 30 个交易日
        existing = lhb_daily 已有的 trade_date 集合
        todo     = [d for d in recent if d not in existing]

    * 表为空 → ``todo`` = 窗口内全部（≤30）；
    * 历史有空洞 → 只补缺的那些。

    设计记录（为何不用「只向前回补 ``d > last``」）：``last = MAX(trade_date)``
    可能落在**历史中段**——实测 2026-10-09，其下仍有 09-21…10-08 共 6 个空洞；
    ``d > last`` 只取 10-09 之后的日期，会永久漏掉 MAX 之前的空洞。故这里用
    「缺失集合」而非「> last」。日历**取自 ``daily_kline`` 的 DISTINCT trade_date**
    （升序，与 ``check_data_freshness.choose_base_date`` 同源），**绝不用 date.today()**；
    上界 = 日历末交易日，**不依赖入参 ``base_date``**。

    单日失败只 ``logger.warning`` 留痕、不拖垮其余日（结果里带上该日错误）；
    ``todo`` 为空 → **零请求**，返回空列表。
    """
    import data.database as dbmod
    import data.lhb as m

    conn = dbmod.get_connection(read_only=True)
    try:
        rows = conn.execute(
            "SELECT DISTINCT trade_date FROM daily_kline "
            "WHERE trade_date IS NOT NULL ORDER BY trade_date").fetchall()
        calendar = [r[0] for r in rows if r[0] is not None]
        existing = {r[0] for r in conn.execute(
            "SELECT DISTINCT trade_date FROM lhb_daily").fetchall() if r[0] is not None}
    finally:
        conn.close()                                   # 读完即关

    recent = calendar[-_LHB_BACKFILL_MAX_DAYS:]
    todo = [d for d in recent if d not in existing]
    if not todo:
        return []

    results: list[dict] = []
    for d in todo:
        try:
            df = m.get_lhb_daily(date=d.strftime("%Y%m%d"), force_refresh=True)
            results.append({"date": d.isoformat(),
                            "rows": 0 if df is None else len(df)})
        except Exception as e:                         # 单日失败不拖垮其余日
            logger.warning("龙虎榜回补单日失败 date=%s: %r", d, e)
            results.append({"date": d.isoformat(), "error": repr(e)[:200]})
    return results


#: 涨停池单次回补最多向上游发起的请求数（与 lhb 同口径，防横扫）。
_ZT_BACKFILL_MAX_DAYS = 30


def _run_zt_pool(base_date: str | None, today: str) -> object:
    """按交易日**逐日回补** ``zt_pool_daily`` 的 ``zt`` 类型（只补窗口内缺失日）。

    为什么必须回补：涨停池原先**没有任何每日刷新入口** —— 本工具的 ``ITEMS`` 里
    从来没有它，唯一写入路径是用户手动打开 UI 的「涨停」页（``get_zt_pool``）。
    实测 2026-10-17：库内最新仅 ``2026-10-12``，lag=4 超过新鲜度阈值 2。

    🔴 只补 ``zt`` 一类：
    * ``strong`` / ``broken`` 的上游（``stock_zt_pool_strong_em`` /
      ``stock_zt_pool_zbgc_em``）**没有 date 参数**，只能取当天，无法历史回补；
    * ``previous``（昨日涨停今日表现）可由 ``zt`` + ``daily_kline`` 推导，无需落库。

    规则与 ``_run_lhb`` 完全同构（同一条「缺失集合」规则，兜住表为空与历史空洞）：

        recent   = 日历[-_ZT_BACKFILL_MAX_DAYS:]
        existing = zt_pool_daily 中 pool_type='zt' 的 trade_date 集合
        todo     = [d for d in recent if d not in existing]

    🔴 ``existing`` 必须**按 pool_type='zt' 过滤**：某日可能只有 ``previous`` 行
    （实测 2026-09-28 两类都有、其余日只有 zt），若不筛类型会把「只有 previous
    的日期」误判成已有 zt，从而永久漏补该日。

    单日失败只 ``logger.warning`` 留痕、不拖垮其余日；``todo`` 为空 → 零请求。
    """
    import data.database as dbmod
    import data.zt_pool as m

    conn = dbmod.get_connection(read_only=True)
    try:
        rows = conn.execute(
            "SELECT DISTINCT trade_date FROM daily_kline "
            "WHERE trade_date IS NOT NULL ORDER BY trade_date").fetchall()
        calendar = [r[0] for r in rows if r[0] is not None]
        existing = {r[0] for r in conn.execute(
            "SELECT DISTINCT trade_date FROM zt_pool_daily "
            "WHERE pool_type = 'zt'").fetchall() if r[0] is not None}
    finally:
        conn.close()                                   # 读完即关

    recent = calendar[-_ZT_BACKFILL_MAX_DAYS:]
    todo = [d for d in recent if d not in existing]
    if not todo:
        return []

    results: list[dict] = []
    for d in todo:
        try:
            df = m.get_zt_pool(date=d.strftime("%Y%m%d"), force_refresh=True)
            results.append({"date": d.isoformat(),
                            "rows": 0 if df is None else len(df)})
        except Exception as e:                         # 单日失败不拖垮其余日
            logger.warning("涨停池回补单日失败 date=%s: %r", d, e)
            results.append({"date": d.isoformat(), "error": repr(e)[:200]})
    return results


def _run_industry_spot(base_date: str | None, today: str) -> object:
    import data.industry as m
    return m.fetch_industry_spot()


def _run_stock_news(base_date: str | None, today: str) -> object:
    import data.sentiment as m
    out = []
    for sym in _news_symbols():
        out.append(m.fetch_stock_news(sym))
    return out


@dataclass(frozen=True)
class RefreshItem:
    """一个刷新项。"""
    key: str                                   # 规范短名（报告用）
    table: str                                 # DB 表名
    date_col: str                              # 日期列名
    insert_names: tuple[str, ...]              # 该项会用到的 insert_* 名
    runner: Callable[[str | None, str], object]
    requires_trading_day: bool = False         # True → today != base_date 时 skip
    aliases: tuple[str, ...] = field(default=())


ITEMS: tuple[RefreshItem, ...] = (
    RefreshItem("northbound", "northbound_flow", "trade_date",
                ("insert_northbound_flow",), _run_northbound,
                aliases=("northbound_flow",)),
    RefreshItem("northbound_summary", "northbound_summary", "trade_date",
                ("insert_northbound_summary",), _run_northbound_summary,
                aliases=("northbound_summary",)),
    RefreshItem("margin", "margin_data", "trade_date",
                ("insert_margin_data",), _run_margin,
                aliases=("margin_data",)),
    # 🔴 requires_trading_day=False：回补本就该在**下一个自然日**继续 —— 比如周五
    #    18:00 跑时当日龙虎榜页还空着，周六再跑一次就能拿到。若因「今天不是交易日」
    #    跳过，反倒会漏。``_run_lhb`` 在 ``todo`` 为空时天然零请求，无副作用。
    RefreshItem("lhb", "lhb_daily", "trade_date",
                ("insert_lhb_daily",), _run_lhb,
                requires_trading_day=False, aliases=("lhb_daily",)),
    # 🔴 requires_trading_day=False：同 lhb —— 涨停池回补也该在下一个自然日继续
    #    （周末可补周五漏掉的当日数据）；``todo`` 为空时天然零请求，无副作用。
    RefreshItem("zt_pool", "zt_pool_daily", "trade_date",
                ("insert_zt_pool",), _run_zt_pool,
                requires_trading_day=False, aliases=("zt_pool_daily",)),
    RefreshItem("industry", "industry_spot", "snapshot_date",
                ("insert_industry_spot",), _run_industry_spot,
                requires_trading_day=True, aliases=("industry_spot",)),
    RefreshItem("news", "stock_news", "pub_date",
                ("insert_stock_news",), _run_stock_news,
                aliases=("stock_news",)),
)


def _item_lookup() -> dict[str, RefreshItem]:
    out: dict[str, RefreshItem] = {}
    for it in ITEMS:
        out[it.key] = it
        for a in it.aliases:
            out[a] = it
    return out


# ────────────────────────── 写库桩 / 计数包装 ──────────────────────────

def install_insert_recorders(dry_run: bool) -> dict[str, list]:
    """把 ``data.database`` 的 6 个 ``insert_*`` 换成包装器，返回 ``{名字: [返回行数...]}``。

    * ``dry_run=True``：包装器**不调用原函数**、返回 0，只在记录里追加 ``None``（表示未写）。
    * ``dry_run=False``：调用原函数并记录其返回行数。

    幂等：包装器带 ``_sync_extras_original`` 指回其未包装的原函数；重复调用会先「拆包」
    再包装（避免同一进程内二次 install 时套娃导致 dry-run 开关错乱）。
    🔴 必须在**任何 fetch 之前**调用。
    """
    import data.database as dbmod

    records: dict[str, dict] = {n: {"counts": [], "errors": []} for n in _INSERT_FNS}
    for name in _INSERT_FNS:
        # 拆包：若当前已是本工具的包装器，取其原函数，避免二次 install 套娃。
        original = getattr(getattr(dbmod, name), "_sync_extras_original", getattr(dbmod, name))

        def _make(_name=name, _original=original):
            def _wrapper(*args, **kwargs):
                if dry_run:
                    return 0
                try:
                    n = _original(*args, **kwargs)
                except Exception as exc:
                    # 🔴 记录异常后再原样抛出：fetcher 往往自己 try/except 吞掉写库失败
                    # （如 data/lhb.py 的 insert_lhb_daily 泄漏主键冲突），此处留痕以便判 FAIL。
                    records[_name]["errors"].append(repr(exc)[:300])
                    raise
                try:
                    records[_name]["counts"].append(int(n))
                except (TypeError, ValueError):
                    records[_name]["counts"].append(0)
                return n
            _wrapper._sync_extras_original = _original
            return _wrapper

        setattr(dbmod, name, _make())
    return records


def _written_count(records: dict[str, dict], names: tuple[str, ...], dry_run: bool):
    """本次该项写入的行数；dry-run 或取不到 → ``None``（报告为 n/a）。"""
    if dry_run:
        return None
    vals = [v for n in names for v in records.get(n, {}).get("counts", []) if v is not None]
    return sum(vals) if vals else 0


def _insert_errors(records: dict[str, dict], names: tuple[str, ...]) -> list[str]:
    """本次该项中**被 fetcher 吞掉的写库异常**（如主键冲突），用于判 FAIL 而非 SKIP。"""
    return [e for n in names for e in records.get(n, {}).get("errors", [])]


# ────────────────────────── DB 覆盖与探针 ──────────────────────────

def apply_db_override(db_path: str | None) -> None:
    """在**首次连接之前**把 ``data.database.DB_PATH`` 覆盖为 ``--db`` 指定的库。

    ``get_connection()`` 是进程级单例且引用模块全局 ``DB_PATH`` → 先改全局再连接即生效。
    覆盖后断言属性确实已变（防「以为覆盖了其实没生效」）。
    """
    if not db_path:
        return
    import data.database as dbmod

    p = Path(db_path)
    if not p.exists():
        raise ValueError(f"--db 指定的数据库不存在: {p}")
    dbmod.DB_PATH = p
    assert str(dbmod.DB_PATH) == str(p), "DB_PATH 覆盖失败"
    dbmod.invalidate_cache()   # 清掉可能已缓存的 base_date 等


def _get_base_date() -> str | None:
    """库内最新交易日（``daily_kline.MAX(trade_date)``）。"""
    import data.database as dbmod
    return dbmod.get_latest_trading_date()


def _db_probe(table: str, date_col: str) -> tuple[int, str | None]:
    """返回 ``(行数, MAX(日期列))``；表不存在 / 查询失败 → ``(0, None)``。"""
    import data.database as dbmod
    conn = dbmod.get_connection(read_only=True)
    try:
        if not dbmod._table_exists(conn, table):
            return 0, None
        row = conn.execute(f"SELECT COUNT(*), MAX({date_col}) FROM {table}").fetchone()
        if not row:
            return 0, None
        n = int(row[0]) if row[0] is not None else 0
        mx = str(row[1]) if row[1] is not None else None
        return n, mx
    except Exception:
        return 0, None


def _news_symbols() -> list[str]:
    """``stock_news`` 表里已有新闻的股票代码（刷新的目标集合，有界）。"""
    import data.database as dbmod
    conn = dbmod.get_connection(read_only=True)
    try:
        if not dbmod._table_exists(conn, "stock_news"):
            return []
        rows = conn.execute("SELECT DISTINCT symbol FROM stock_news").fetchall()
        return sorted({str(r[0]).strip() for r in rows if r and r[0] is not None})
    except Exception:
        return []


# ────────────────────────── 主流程 ──────────────────────────

def _one_line(key: str, pre, post, written, secs: float, status: str, reason: str) -> str:
    w = "n/a" if written is None else str(written)
    tail = f"{status}" + (f": {reason}" if reason else "")
    return f"{key} | pre={pre} | post={post} | written={w} | {secs:.2f}s | {tail}"


def run(selected: list[RefreshItem], dry_run: bool, db_path: str | None) -> int:
    """串行刷新 ``selected``；返回退出码（0 成功 / 4 有失败）。"""
    apply_db_override(db_path)          # 🔴 必须早于任何连接
    base_date = _get_base_date()
    today = date.today().isoformat()

    print(f"[sync_market_extras] base_date={base_date} today={today} "
          f"dry_run={dry_run} items={[it.key for it in selected]}")

    records = install_insert_recorders(dry_run)

    failed: list[str] = []
    for it in selected:
        pre_n, pre_max = _db_probe(it.table, it.date_col)
        t0 = time.perf_counter()
        written = None
        post_n, post_max = pre_n, pre_max
        status, reason = "OK", ""
        try:
            if it.requires_trading_day and (base_date is None or today != base_date):
                status = "SKIP"
                reason = (f"非交易日或无基准日（base_date={base_date} today={today}）；"
                          f"该项日期取自 wall-clock，跳过以避开非交易日快照")
            else:
                it.runner(base_date, today)
                post_n, post_max = _db_probe(it.table, it.date_col)
                written = _written_count(records, it.insert_names, dry_run)
                swallowed = _insert_errors(records, it.insert_names)
                if dry_run:
                    status, reason = "OK", "dry-run 未写库"
                elif swallowed:
                    # 写库失败被 fetcher 吞掉（如主键冲突）→ 判 FAIL，绝不谎报 SKIP。
                    status = "FAIL"
                    reason = "写库失败（被 fetcher 吞掉）: " + " | ".join(swallowed)
                elif written == 0 and post_max == pre_max and post_n == pre_n:
                    status, reason = "SKIP", "无新数据（MAX 与行数均未变）"
                else:
                    status, reason = "OK", ""
        except Exception as exc:                     # 单项失败不中断其余项
            status = "FAIL"
            reason = repr(exc)[:300]
            # 失败后仍重探一次（_db_probe 内部已兜底，不会抛）——
            # 若写入部分成功也可如实反映 post 状态。
            post_n, post_max = _db_probe(it.table, it.date_col)

        if status == "FAIL" and it.key not in failed:
            failed.append(it.key)
        secs = time.perf_counter() - t0
        print(_one_line(it.key, pre_max, post_max, written, secs, status, reason))

    if failed:
        print(f"[sync_market_extras] FAILED items: {', '.join(failed)}")
        return EXIT_FAILED
    print("[sync_market_extras] all items OK (skips are normal)")
    return EXIT_OK


def _parse_only(values: list[str]) -> list[str]:
    keys: list[str] = []
    for v in values:
        for part in str(v).split(","):
            part = part.strip()
            if part:
                keys.append(part)
    return keys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sync_market_extras",
        description="串行刷新只靠 UI 点击才更新的市场附件表"
                    "（northbound/northbound_summary/margin/lhb/zt_pool/industry_spot/stock_news）",
    )
    parser.add_argument("--only", action="append", default=[],
                        help="只跑指定项，可多次或逗号分隔："
                             "northbound,northbound_summary,margin,lhb,zt_pool,industry,news")
    parser.add_argument("--dry-run", action="store_true", help="只取数不写库")
    parser.add_argument("--db", default=None, help="覆盖 data.database.DB_PATH（用于副本自测）")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)

    lookup = _item_lookup()
    keys = _parse_only(args.only)
    if keys:
        unknown = [k for k in keys if k not in lookup]
        if unknown:
            print(f"[sync_market_extras] 未知 --only 项: {unknown}；"
                  f"可用: {sorted({it.key for it in ITEMS})}")
            return EXIT_USAGE
        selected: list[RefreshItem] = []
        for k in keys:
            it = lookup[k]
            if it not in selected:
                selected.append(it)
    else:
        selected = list(ITEMS)

    try:
        return run(selected, args.dry_run, args.db)
    except ValueError as exc:                        # --db 不存在等用法错误
        print(f"[sync_market_extras] 用法错误: {exc}")
        return EXIT_USAGE


if __name__ == "__main__":
    raise SystemExit(main())
