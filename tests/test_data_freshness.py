"""M12-A 数据新鲜度巡检 —— 纯函数护栏 + 承重用例（长假不误报）+ UI 冒烟。

本文件是 ``tools/check_data_freshness.py`` 的**防回退守卫**。它不联网、不写库；
仅「活库集成」与「UI 冒烟」两个用例会以**只读**方式打开库（被独占则精确 skip）。

🔴 证伪力映射（把下列实现回退，对应断言必变红 —— 请勿删除这些用例）
--------------------------------------------------------------------------------
* 把基准日改成自然日 ``date.today()``（不再用 ``choose_base_date`` 的库内最新交易日）
    → ``test_base_date_is_last_trading_day_not_wall_clock``、
      ``test_long_holiday_no_false_alarm_for_last_trading_day``、
      ``test_tool_source_has_no_wall_clock_today``、
      ``test_live_db_base_date_is_last_trading_day`` 变红。
* 把 lag 从「交易日」改回「自然日」
    → ``test_compute_lag_counts_trading_days``、
      ``test_compute_lag_last_is_base_is_zero``、
      ``test_long_holiday_no_false_alarm_for_last_trading_day`` 变红。
* 让 static / internal / event / periodic 类别也参与报警
    → ``test_non_judged_categories_never_violate`` 变红。
* 把 daily 阈值放宽到让「正常低频表」与「真停更表」同档
    → ``test_thresholds_flag_stale_but_pass_on_demand`` 变红。
* ``compute_lag`` 丢掉「非交易日取 <= 的最大位置」语义
    → ``test_compute_lag_non_trading_day_uses_previous`` 变红。
* 缺失表 / 无数据不再算超期
    → ``test_inspect_db_missing_daily_table_is_violation`` 变红。
* 把派生缓存 ``ml_factor_cache`` 改回 daily（恢复报警）
    → ``test_ml_factor_cache_is_show_only`` 变红。
* ``index_daily`` 不再报警（它是信号闭环超额收益的基准，停更要报）
    → ``test_inspect_db_missing_daily_table_is_violation`` 变红。
* 删掉 ``trade_ledger`` / ``fund_flow_daily_em`` 任一条 spec（重建覆盖盲区）
    → ``test_table_specs_include_ledger_and_em_backfill``、
      ``test_table_specs_unique_and_counted`` 变红。
* 删掉工单 ③-1 新增的 ``industry_class_pit`` spec（掩盖行业分类 PIT 表覆盖盲区）
    → ``test_table_specs_unique_and_counted`` 变红（计数回到 24 即偏离 25）。
* 把 ``northbound_summary`` 从 daily 改成 static（放弃「北向汇总链路静默停更」的唯一告警）
    → ``test_northbound_summary_is_alerted`` 变红。
* 把 ``trade_ledger`` / ``fund_flow_daily_em`` 改回 daily（空表恒报 → 退出码永久钉 4）
    → ``test_ledger_and_em_backfill_are_show_only`` 变红。
"""
from __future__ import annotations

import ast
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import tools.check_data_freshness as fresh  # noqa: E402

_TOOL_PATH = _ROOT / "tools" / "check_data_freshness.py"


def _d(y: int, m: int, d: int) -> date:
    """日期快捷构造。"""
    return date(y, m, d)


def _seq_day(i: int) -> date:
    """第 i 个「合成交易日」（相邻差 1 自然日，仅用于验证按交易日计数）。"""
    return date(2026, 1, 1) + timedelta(days=i)


def _evaluate(cal, last, max_lag=1, category="daily"):
    """按给定交易日历 + 表最新日期，跑一遍「算 lag → 评估状态」，返回该行。"""
    base = fresh.choose_base_date(cal)
    lag = fresh.compute_lag(cal, base, last)
    raw = {"table": "t", "date_col": "d", "category": category,
           "last_value": last.isoformat() if last else None,
           "lag": lag, "max_lag": max_lag, "note": ""}
    return fresh.evaluate_freshness([raw])[0]


# ══════════════════════════ 1. compute_lag（纯函数） ══════════════════════════

def test_compute_lag_last_is_base_is_zero():
    """表 max == 基准日 → lag = 0。"""
    cal = [_d(2026, 9, 28), _d(2026, 9, 29), _d(2026, 9, 30)]
    assert fresh.compute_lag(cal, _d(2026, 9, 30), _d(2026, 9, 30)) == 0


def test_compute_lag_counts_trading_days():
    """早 N 个交易日 → lag = N（按位置差，不是自然日差）。"""
    cal = [_seq_day(i) for i in range(10)]        # 10 个交易日
    base = cal[-1]
    assert fresh.compute_lag(cal, base, cal[-1]) == 0
    assert fresh.compute_lag(cal, base, cal[-3]) == 2
    assert fresh.compute_lag(cal, base, cal[0]) == 9


def test_compute_lag_non_trading_day_uses_previous():
    """表 max 落在**非交易日** → 取 <= 它的最大位置（最近一个不晚于它的交易日）。"""
    cal = [_d(2026, 9, 28), _d(2026, 9, 30)]      # 日历跳过 9/29（视为假期）
    base = _d(2026, 9, 30)
    # 9/29 非交易日 → 回退到 9/28（位置 0）→ lag = 1
    assert fresh.compute_lag(cal, base, _d(2026, 9, 29)) == 1
    # 表 max 晚于基准日（如 10/3 周末）→ 取 <= 的最大位置 = 9/30 → lag = 0
    assert fresh.compute_lag(cal, base, _d(2026, 10, 3)) == 0


def test_compute_lag_before_calendar_returns_base_index():
    """早于**整个**日历 → 取首日位置 0（lag = 基准日在日历中的下标），语义明确。"""
    cal = [_d(2026, 9, 28), _d(2026, 9, 29), _d(2026, 9, 30)]
    base = cal[-1]
    assert fresh.compute_lag(cal, base, _d(2000, 1, 1)) == len(cal) - 1


def test_compute_lag_none_inputs():
    """任一必要输入缺失 → None（无法判定，不是 0）。"""
    cal = [_d(2026, 9, 30)]
    assert fresh.compute_lag(cal, _d(2026, 9, 30), None) is None
    assert fresh.compute_lag([], _d(2026, 9, 30), _d(2026, 9, 30)) is None
    assert fresh.compute_lag(cal, None, _d(2026, 9, 30)) is None


# ══════════════════════════ 2. 基准日（不是自然日！） ══════════════════════════

def test_base_date_is_last_trading_day_not_wall_clock():
    """基准日 = 交易日历最后一个交易日；空日历 → None。"""
    cal = [_d(2026, 9, 28), _d(2026, 9, 29), _d(2026, 9, 30)]
    assert fresh.choose_base_date(cal) == _d(2026, 9, 30)
    assert fresh.choose_base_date([]) is None


def test_tool_source_has_no_wall_clock_today():
    """🔴 铁律守卫：巡检工具源码中**不得出现** ``.today()`` 调用。

    基准日必须来自库内交易日历；一旦有人改回 ``date.today()``，本断言立刻变红
    （与运行当天日期无关 —— 这是纯静态检查）。
    """
    tree = ast.parse(_TOOL_PATH.read_text(encoding="utf-8"), filename=str(_TOOL_PATH))
    bad_lines = [
        node.lineno for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "today"
    ]
    assert bad_lines == [], (
        f"tools/check_data_freshness.py 不得调用 .today()（基准日须取库内最新交易日）："
        f"行 {bad_lines}")


# ══════════════════════════ 3. 承重：长假不误报 ══════════════════════════

def test_long_holiday_no_false_alarm_for_last_trading_day():
    """🔴 本任务的灵魂用例：长假期间不得把「节前最后交易日」误判为超期。

    固定输入：交易日历截止节前最后交易日 2026-09-30；「今天」是长假中的 2026-10-08。
    基准日取交易日历末日 → 2026-09-30；该表 max=2026-09-30 → lag=0 → 新鲜。

    若有人把基准日改成 ``date.today()``（长假期间 = 2026-10-08），或把 lag 改成自然日
    （8 个自然日 > 阈值 1），本用例必红。
    """
    cal = [_d(2026, 9, 29), _d(2026, 9, 30)]     # 节前最后两个交易日
    base = fresh.choose_base_date(cal)
    assert base == _d(2026, 9, 30)               # 不是长假里的 2026-10-08
    assert base in cal                           # 基准日必须是库内交易日

    row = _evaluate(cal, _d(2026, 9, 30), max_lag=1)
    assert row["lag"] == 0
    assert row["status"] == "ok"
    assert row["is_violation"] is False
    assert fresh.evaluate_exit_code([row]) == fresh.EXIT_OK


def test_stale_table_beyond_38_trading_days_is_flagged():
    """承重：落后 38 个交易日的表必须被判「超期」。"""
    cal = [_seq_day(i) for i in range(40)]       # 40 个交易日，base 在末位
    last = cal[1]                                # 位置 1 → lag = 39 - 1 = 38
    row = _evaluate(cal, last, max_lag=1)
    assert row["lag"] == 38
    assert row["status"] == "stale"
    assert row["is_violation"] is True
    assert fresh.evaluate_exit_code([row]) == fresh.EXIT_STALE


# ══════════════════════════ 4. 类别与阈值 ══════════════════════════

@pytest.mark.parametrize("category", ["periodic", "static", "internal", "event"])
def test_non_judged_categories_never_violate(category):
    """不可判类别（static/internal/event/periodic）一律「只展示」，绝不产生 violation。"""
    raw = {"table": "t", "date_col": "d", "category": category,
           "last_value": "2020-01-01", "lag": 9999, "max_lag": None, "note": ""}
    row = fresh.evaluate_freshness([raw])[0]
    assert row["status"] == "info"
    assert row["is_violation"] is False
    assert fresh.evaluate_exit_code([row]) == fresh.EXIT_OK


def test_table_specs_unique_and_counted():
    """表清单**恰为 25 张**、无重复。

    这是一个**有意的绊线**（tripwire）：``TABLE_SPECS`` 增删表时本用例必红，逼开发者显式
    确认「新表该不该报警、该登记几处」（见 ``docs/northbound_summary_plan.md`` §3.3⑤
    与「新增一张表需登记三处」的纪律）。25 = 补进 ``trade_ledger`` / ``fund_flow_daily_em``
    两张盲区表、于 ``2026-10-13`` 补进 ``northbound_summary``、再于工单 ③-1 补进
    ``industry_class_pit``（归 static，历史重建表）后的计数。

    27 = 上述 25 + 下面两张（都是**真实登记**，不是消音）：

    * ``fund_flow_daily_tx``（2026-11-23）—— 腾讯资金流源，与 em 表同属 internal
      （无常驻更新链路、未进因子链路）。
    * ``mf_strength_daily``（2026-11-24）—— 主力资金强度预计算窄表，由 tx 表派生，
      仅服务 ``daily_picks --mf``（默认关）。归 internal 的理由见其 TableSpec 说明。

    ⚠️ 改这个数字之前先问自己：这是真的登记了一处，还是在给绊线「消音」？
    """
    names = [s.table for s in fresh.TABLE_SPECS]
    assert len(names) == 27
    assert len(set(names)) == 27


def test_daily_have_threshold_others_none():
    """daily 类必须带 >=1 的整数阈值；其余四类必须 max_lag=None（只展示）。"""
    for spec in fresh.TABLE_SPECS:
        if spec.category == "daily":
            assert isinstance(spec.max_lag, int) and spec.max_lag >= 1, spec
        else:
            assert spec.max_lag is None, spec


def test_ml_factor_cache_is_show_only():
    """派生缓存 ``ml_factor_cache`` 必须归「仅展示」（非 daily，max_lag=None），不参与报警。

    理由：它按 ``(trade_date, version)`` 按需写入，陈旧只导致下次重算，不影响任何数据正确性。
    若有人把它改回 daily（恢复报警），本断言必红。
    """
    specs = {s.table: s for s in fresh.TABLE_SPECS}
    spec = specs["ml_factor_cache"]
    assert spec.category != "daily"
    assert spec.max_lag is None
    row = fresh.evaluate_freshness([{
        "table": "ml_factor_cache", "date_col": "trade_date", "category": spec.category,
        "last_value": "2026-09-10", "lag": 13, "max_lag": spec.max_lag, "note": ""}])[0]
    assert row["status"] == "info"
    assert row["is_violation"] is False


def test_stock_news_is_show_only():
    """``stock_news`` 必须归「仅展示」（非 daily，max_lag=None），不参与报警。

    理由（实测）：它是「个股新闻**按需缓存**」—— 每日刷新目标 = 表内**已有** symbol
    （``tools/sync_market_extras.py::_news_symbols``），覆盖随用户查过哪些票而变（实测全表
    仅 1 个 symbol），**不是市场级日频表**，其滞后取决于被跟踪票的公告节奏 → 定不出稳定阈值。
    旧配置（daily + max_lag=2）下它曾是 ``(8)`` 退出码 4 的**唯一**来源 ⇒ 「rc=4」失去区分度。

    证伪力：把它改回 daily → 本用例立刻变红（同时 ``test_daily_have_threshold_others_none``
    也会因 max_lag=None 而红）。
    """
    specs = {s.table: s for s in fresh.TABLE_SPECS}
    spec = specs["stock_news"]
    assert spec.category != "daily"
    assert spec.max_lag is None
    row = fresh.evaluate_freshness([{
        "table": "stock_news", "date_col": "pub_date", "category": spec.category,
        "last_value": "2026-09-30", "lag": 3, "max_lag": spec.max_lag, "note": ""}])[0]
    assert row["status"] == "info"
    assert row["is_violation"] is False


def test_northbound_summary_is_alerted():
    """``northbound_summary`` 必须留在 **daily（参与报警）**，``max_lag`` 为正整数。

    理由（``docs/northbound_summary_plan.md`` §3.3⑤）：它的刷新链路是 ``sync_market_extras``
    的**独立** item「northbound_summary」（与 ``northbound`` item 分开、各自独立 API 调用与
    失败模式）⇒ 若静默失败会**无声变旧**，而 ``northbound_flow`` **兜不住它**（两张表两条链路）。
    它每交易日必刷新（2026-10-13 首次真实同步已落 4 行），不会像 ``industry_spot`` 那样因 0 行
    把退出码永久钉在 4 —— 这正是它与 ``stock_news``（归 static）的关键区别。

    证伪力：把它改成 static / internal（``max_lag=None``）→ 本用例立刻变红。
    """
    specs = {s.table: s for s in fresh.TABLE_SPECS}
    spec = specs["northbound_summary"]
    assert spec.category == fresh.CATEGORY_DAILY
    assert isinstance(spec.max_lag, int) and spec.max_lag >= 1
    assert spec.date_col == "trade_date"


def test_table_specs_include_ledger_and_em_backfill():
    """两张覆盖盲区表（``trade_ledger`` / ``fund_flow_daily_em``）必须真的在 ``TABLE_SPECS`` 里。

    证伪力：删掉任一 TableSpec → 本用例立刻变红（覆盖盲区重新出现，
    这两张表既不报警也不展示）。
    """
    names = {s.table for s in fresh.TABLE_SPECS}
    assert "trade_ledger" in names
    assert "fund_flow_daily_em" in names


def test_ledger_and_em_backfill_are_show_only():
    """``trade_ledger`` 归 static、``fund_flow_daily_em`` 归 internal —— 两者都「只展示不报警」。

    语义（按 ``TableSpec`` 字段名/属性取，**禁止位置索引**）：
      * ``trade_ledger`` —— 用户纸面/实盘台账，新计划须人工 ``--commit`` 才落库
        （每日链路 (6) 不带 --commit，仅自动结算）→ 停更≠系统故障，类比 ``watchlist`` → static。
      * ``fund_flow_daily_em`` —— 东财一次性回填源、无常驻更新链路、当前 0 行，
        类比 ``ml_factor_cache`` → internal。

    证伪力（本用例不是恒真）：把任一 category 改成 ``daily`` → 第一段断言（须等于选定的
    非 daily 值）变红；同时第二段功能性断言也变红 —— 0 行（lag=None）会被
    ``evaluate_freshness`` 判成 ``no_data`` + ``is_violation=True``，退出码永久钉在 4。
    这正是要防的「每天恒报警 → 真告警失敏」。
    """
    specs = {s.table: s for s in fresh.TABLE_SPECS}
    ledger = specs["trade_ledger"]
    em = specs["fund_flow_daily_em"]

    # 1) 类别语义锚点：非 daily、max_lag=None。
    assert ledger.category == fresh.CATEGORY_STATIC
    assert em.category == fresh.CATEGORY_INTERNAL
    for spec in (ledger, em):
        assert spec.category != fresh.JUDGED_CATEGORY
        assert spec.max_lag is None

    # 2) 功能性佐证：空表（lag=None）也必须判「仅展示」，绝不产生 violation。
    for spec in (ledger, em):
        row = fresh.evaluate_freshness([{
            "table": spec.table, "date_col": spec.date_col,
            "category": spec.category, "last_value": None,
            "lag": None, "max_lag": spec.max_lag, "note": ""}])[0]
        assert row["status"] == "info"
        assert row["is_violation"] is False
        assert fresh.evaluate_exit_code([row]) == fresh.EXIT_OK

    # 3) 判别性反例：同样的空输入若归 daily，就立刻变 no_data + violation（要防的坏情形）。
    for spec in (ledger, em):
        bad = fresh.evaluate_freshness([{
            "table": spec.table, "date_col": spec.date_col,
            "category": fresh.CATEGORY_DAILY, "last_value": None,
            "lag": None, "max_lag": 1, "note": ""}])[0]
        assert bad["status"] == "no_data"
        assert bad["is_violation"] is True
        assert fresh.evaluate_exit_code([bad]) == fresh.EXIT_STALE


def test_thresholds_flag_stale_but_pass_on_demand():
    """阈值必须能区分「正常低频表」与「大停更表」（合成场景：正常低频 lag=2、大停更 lag=38）。

    注：这里的 lag=2 / lag=38 是**合成构造**（见下方 ``_seq_day`` 日历），不是任何具体表的
    实测读数——避免把「某表当前恰好停更 N 天」这种会随业务变化的数字钉死在断言里。
    """
    specs = {s.table: s for s in fresh.TABLE_SPECS}
    # 正常低频（按需触发）：阈值 >= 2，使实测 lag=2 判「正常」
    assert specs["industry_spot"].max_lag >= 2
    assert specs["lhb_daily"].max_lag >= 2
    # 真停更：阈值必须 < 38，否则 38 个交易日的大停更被放过
    assert specs["northbound_flow"].max_lag < 38

    cal = [_seq_day(i) for i in range(40)]
    base = cal[-1]
    spot = fresh.evaluate_freshness([{
        "table": "industry_spot", "date_col": "d", "category": "daily",
        "last_value": None, "lag": fresh.compute_lag(cal, base, cal[-3]),  # lag=2
        "max_lag": specs["industry_spot"].max_lag, "note": ""}])[0]
    nb = fresh.evaluate_freshness([{
        "table": "northbound_flow", "date_col": "d", "category": "daily",
        "last_value": None, "lag": fresh.compute_lag(cal, base, cal[1]),   # lag=38
        "max_lag": specs["northbound_flow"].max_lag, "note": ""}])[0]
    assert spot["lag"] == 2 and spot["status"] == "ok"
    assert nb["lag"] == 38 and nb["status"] == "stale"


# ══════════════════════════ 5. 日期解析 / 标签 / 退出码 ══════════════════════════

def test_parse_date_value_variants():
    """兼容 DATE / TIMESTAMP / ``YYYYMMDD``（VARCHAR 财报列）。"""
    assert fresh.parse_date_value("20260630") == _d(2026, 6, 30)
    assert fresh.parse_date_value("2026-06-30") == _d(2026, 6, 30)
    assert fresh.parse_date_value("2026-06-30 09:30:00") == _d(2026, 6, 30)
    assert fresh.parse_date_value(_d(2026, 6, 30)) == _d(2026, 6, 30)
    assert fresh.parse_date_value(datetime(2026, 6, 30, 9, 0)) == _d(2026, 6, 30)
    assert fresh.parse_date_value(None) is None
    assert fresh.parse_date_value("") is None
    assert fresh.parse_date_value("not-a-date") is None


def test_status_labels_are_human_readable():
    assert "正常" in fresh.status_label("ok")
    assert "超期" in fresh.status_label("stale")
    assert "无数据" in fresh.status_label("no_data")
    assert "仅展示" in fresh.status_label("info")


def test_exit_codes_are_zero_and_four():
    """本工具只用 0 / 4（1/2/3 已被 check_db_integrity 占用）。"""
    assert fresh.EXIT_OK == 0
    assert fresh.EXIT_STALE == 4
    ok = fresh.evaluate_freshness([{"table": "t", "category": "daily",
                                    "lag": 1, "max_lag": 1, "date_col": "d",
                                    "last_value": None, "note": ""}])
    assert fresh.evaluate_exit_code(ok) == 0


# ══════════════════════════ 6. inspect_db（合成库，不碰生产库） ══════════════════════════

def test_inspect_db_synthetic(tmp_path):
    """在临时库上跑通端到端：基准日、lag、event 不报警、缺失 daily 表记 violation。"""
    duckdb = pytest.importorskip("duckdb")
    db = tmp_path / "syn.duckdb"
    con = duckdb.connect(str(db))
    try:
        con.execute("CREATE TABLE daily_kline(symbol VARCHAR, trade_date DATE)")
        con.execute("INSERT INTO daily_kline VALUES "
                    "('600000', DATE '2026-09-29'), ('600000', DATE '2026-09-30')")
        con.execute("CREATE TABLE northbound_flow(trade_date DATE)")
        con.execute("INSERT INTO northbound_flow VALUES (DATE '2026-09-29')")
        con.execute("CREATE TABLE xdxr_event(symbol VARCHAR, ex_date DATE)")
        con.execute("INSERT INTO xdxr_event VALUES ('600000', DATE '2027-01-01')")
    finally:
        con.close()

    report = fresh.inspect_db(db)
    rows = {r["table"]: r for r in report["rows"]}

    assert report["base_date"] == "2026-09-30"                 # 库内最新交易日
    assert report["calendar_last"] == "2026-09-30"
    assert rows["daily_kline"]["lag"] == 0
    assert rows["daily_kline"]["status"] == "ok"
    assert rows["northbound_flow"]["lag"] == 1                 # 9/29 是交易日
    # event 类别（未来除权日）不得报警
    assert rows["xdxr_event"]["status"] == "info"
    assert rows["xdxr_event"]["is_violation"] is False
    assert report["summary"]["n_tables"] == len(fresh.TABLE_SPECS)   # 报告须覆盖全部登记表（不把计数钉死）


def test_inspect_db_missing_daily_table_is_violation(tmp_path):
    """承重：daily 类表**缺失 / 无数据**必须记 violation（空表比过期更危险）。"""
    duckdb = pytest.importorskip("duckdb")
    db = tmp_path / "syn2.duckdb"
    con = duckdb.connect(str(db))
    try:
        con.execute("CREATE TABLE daily_kline(symbol VARCHAR, trade_date DATE)")
        con.execute("INSERT INTO daily_kline VALUES ('600000', DATE '2026-09-30')")
    finally:
        con.close()

    report = fresh.inspect_db(db)
    rows = {r["table"]: r for r in report["rows"]}
    assert rows["index_daily"]["status"] == "no_data"
    assert rows["index_daily"]["is_violation"] is True
    assert report["exit_code"] == fresh.EXIT_STALE


def test_inspect_db_missing_file_raises(tmp_path):
    """库文件缺失 → 明确异常（不静默返回空结果）。"""
    with pytest.raises(fresh.DatabaseUnavailableError):
        fresh.inspect_db(tmp_path / "nope.duckdb")


# ══════════════════════════ 7. 活库集成（只读；被独占则 skip） ══════════════════════════

def _assert_status_lag_self_consistent(rows):
    """断言每一行的 ``status`` 与其 ``lag`` / ``max_lag`` 自洽（**不**钉死任何具体表读数）。

    规则（与 ``fresh.evaluate_freshness`` 的语义一一对应）：
      * 非 ``daily`` 类（static/internal/event/periodic）→ ``status == "info"``
        （「· 仅展示」系列，lag 可能为 None，**不**参与比较）。
      * ``daily`` 且 ``lag is None``（无数据）→ ``status == "no_data"``
        （单独处理，**绝不**把 None 拿去和阈值比较）。
      * ``daily`` 且 ``lag is not None`` → ``status in {"ok", "stale"}`` 且
        ``(status == "stale") == (lag > max_lag)``。

    证伪力：把 ``evaluate_freshness`` 的 ok / stale 判定写反（如 ``lag > max_lag`` 判 ok /
    ``lag <= max_lag`` 判 stale）→ 第一段「有 lag 的 daily 行」立刻触发断言，用例变红。
    """
    for r in rows:
        if r["category"] != fresh.JUDGED_CATEGORY:
            assert r["status"] == "info", r
            continue
        if r["lag"] is None:
            assert r["status"] == "no_data", r
            continue
        assert r["max_lag"] is not None, r
        assert r["status"] in ("ok", "stale"), r
        assert (r["status"] == "stale") == (r["lag"] > r["max_lag"]), r


def test_live_db_base_date_is_last_trading_day():
    """活库：基准日必须 = 交易日历末日；且全表 ``status`` / ``lag`` 自洽。

    🔴 原断言「``northbound_flow`` 必为 stale」已被业务修复**作废**：``2d067de`` 给该表接上
    每日刷新链路（``tools/sync_market_extras.py``）后，2026-10-12 的计划任务已把它更新到当日
    （lag=0 → ``status='ok'``）。故不再钉死任何具体表的读数，改为断言**跨全表的不变量**：
    ``status == "stale"`` ⟺ ``lag > max_lag``（daily 类）——这样即使业务再变，用例仍承重。

    证伪力：把 ``evaluate_freshness`` 的 ok / stale 判定写反 → 本用例必红。
    """
    import config

    if not Path(config.DB_PATH).exists():
        pytest.skip(f"生产库不存在：{config.DB_PATH}")
    try:
        report = fresh.inspect_db(config.DB_PATH)
    except fresh.DatabaseUnavailableError as exc:
        pytest.skip(f"活库不可只读打开（应用可能正在运行）：{exc}")

    assert report["base_date"] == report["calendar_last"]
    _assert_status_lag_self_consistent(report["rows"])


# ══════════════════════════ 8. UI 冒烟（AppTest 驱动新区块） ══════════════════════════

def _count(at, name: str) -> int:
    """安全读取 AppTest 上某类元素的数量（版本差异时返回 0）。"""
    try:
        return len(getattr(at, name))
    except Exception:  # noqa: BLE001 - 元素类型缺失不致命
        return 0


def test_freshness_section_renders_without_crash(tmp_path):
    """驱动真实 ``tabs.tab15_database._render_freshness()``：不抛异常且渲染出内容。

    不是橡胶图章：额外要求出现「数据新鲜度」标题，且渲染出表格 **或** 「库被独占」提示。
    """
    try:
        from streamlit.testing.v1 import AppTest
    except Exception as exc:  # noqa: BLE001 - streamlit 版本过低 / 无 testing
        pytest.skip(f"streamlit.testing 不可用：{exc}")

    driver = tmp_path / "_drive_freshness.py"
    driver.write_text(
        "import os, sys\n"
        f"sys.path.insert(0, r'{_ROOT}')\n"
        f"os.chdir(r'{_ROOT}')\n"
        "import tabs.tab15_database as t15\n"
        "t15._render_freshness()\n",
        encoding="utf-8",
    )

    at = AppTest.from_file(str(driver))
    at.run()

    assert len(at.exception) == 0, f"_render_freshness 抛异常：{at.exception}"

    titles = " ".join(getattr(m, "value", "") for m in at.markdown)
    titles += " ".join(getattr(s, "value", "") for s in getattr(at, "subheader", []))
    assert "数据新鲜度" in titles, f"未渲染「数据新鲜度」区块标题：{titles!r}"

    rendered = (_count(at, "dataframe") + _count(at, "info")
                + _count(at, "warning") + _count(at, "success"))
    assert rendered > 0, "区块未渲染任何元素（疑似静默跳过）"


# ══════════════════ 7. 表内缺口审计（只展示，不影响退出码） ══════════════════
# 🔴 证伪力：把 find_internal_gaps 的「只查表自身区间内」去掉（改成整个窗口）
#           → test_gaps_ignore_days_before_first_row 红；
#           让它对 periodic 也生效 → test_gaps_skip_non_daily_category 红；
#           把它接进 exit_code → test_gaps_never_change_exit_code 红。

def _mk_gap_db(tmp_path, name, table_rows: dict):
    """建一个最小库：daily_kline 当日历，另给若干表灌日期。"""
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect(str(tmp_path / name))
    cal = table_rows["daily_kline"]
    con.execute("CREATE TABLE daily_kline(trade_date DATE)")
    con.executemany("INSERT INTO daily_kline VALUES (?)", [[d] for d in cal])
    for table, days in table_rows.items():
        if table == "daily_kline" or days is None:
            continue
        con.execute(f"CREATE TABLE {table}(trade_date DATE)")
        con.executemany(f"INSERT INTO {table} VALUES (?)", [[d] for d in days])
    return con


def test_gaps_detect_internal_hole(tmp_path):
    """区间内缺一天必须被列出来 —— 这是 lag 永远看不见的那类洞。"""
    cal = [_d(2026, 10, 12), _d(2026, 10, 13), _d(2026, 10, 14), _d(2026, 10, 15),
           _d(2026, 10, 16), _d(2026, 10, 19)]
    ff = [d for d in cal if d != _d(2026, 10, 16)]        # 故意缺 10-16
    con = _mk_gap_db(tmp_path, "g1.duckdb",
                     {"daily_kline": cal, "fund_flow_daily": ff})
    try:
        spec = fresh.TableSpec(table="fund_flow_daily", date_col="trade_date",
                               category="daily", max_lag=1)
        assert fresh.find_internal_gaps(con, spec, cal) == [_d(2026, 10, 16)]
    finally:
        con.close()


def test_gaps_ignore_days_before_first_row(tmp_path):
    """表还没开始采集的那几天不算缺口（否则会把「上线前」全报成缺）。"""
    cal = [_d(2026, 10, 12), _d(2026, 10, 13), _d(2026, 10, 14), _d(2026, 10, 15)]
    ff = [_d(2026, 10, 14), _d(2026, 10, 15)]              # 10-14 才开始有数据
    con = _mk_gap_db(tmp_path, "g2.duckdb",
                     {"daily_kline": cal, "fund_flow_daily": ff})
    try:
        spec = fresh.TableSpec(table="fund_flow_daily", date_col="trade_date",
                               category="daily", max_lag=1)
        assert fresh.find_internal_gaps(con, spec, cal) == []
    finally:
        con.close()


def test_gaps_skip_non_daily_category(tmp_path):
    """periodic（季报）跟交易日历没有可比性，不得参与缺口审计。"""
    cal = [_d(2026, 10, 12), _d(2026, 10, 13)]
    con = _mk_gap_db(tmp_path, "g3.duckdb", {"daily_kline": cal})
    try:
        spec = fresh.TableSpec(table="financial_data", date_col="report_period",
                               category="periodic", max_lag=None)
        assert fresh.find_internal_gaps(con, spec, cal) == []
    finally:
        con.close()


def test_gaps_missing_table_is_empty(tmp_path):
    cal = [_d(2026, 10, 12), _d(2026, 10, 13)]
    con = _mk_gap_db(tmp_path, "g4.duckdb", {"daily_kline": cal})
    try:
        spec = fresh.TableSpec(table="no_such_table", date_col="trade_date",
                               category="daily", max_lag=1)
        assert fresh.find_internal_gaps(con, spec, cal) == []
    finally:
        con.close()


def test_gaps_never_change_exit_code(tmp_path):
    """承重：缺口只展示，退出码只看 rows / off_calendar / stale_snapshot。"""
    cal = [_d(2026, 10, 12), _d(2026, 10, 13), _d(2026, 10, 14)]
    ff = [_d(2026, 10, 12), _d(2026, 10, 14)]             # 缺 10-13
    con = _mk_gap_db(tmp_path, "g5.duckdb",
                     {"daily_kline": cal, "fund_flow_daily": ff})
    con.close()

    report = fresh.inspect_db(tmp_path / "g5.duckdb")
    gap_tables = {g["table"] for g in report["gaps"]}
    assert "fund_flow_daily" in gap_tables, f"10-13 应被报为缺口：{report['gaps']}"
    assert report["summary"]["n_gap_days"] >= 1
    if not report["off_calendar"] and not report["stale_snapshot"]:
        assert report["exit_code"] == fresh.evaluate_exit_code(report["rows"]), \
            "缺口改变了退出码（应当只展示）"


def test_report_prints_gaps_section(capsys):
    """人读输出必须有「表内缺口」段，且列出具体日期。"""
    report = {
        "db": "x.duckdb", "checked_at": "2026-10-26T00:00:00",
        "base_date": "2026-10-23", "n_trading_days": 1265,
        "calendar_first": "2021-08-02", "calendar_last": "2026-10-23",
        "rows": [], "violations": [], "off_calendar": [], "stale_snapshot": [],
        "gaps": [{"table": "fund_flow_daily", "missing": ["2026-10-23"]}],
        "exit_code": 0,
        "summary": {"n_tables": 25, "n_violations": 0, "n_off_calendar": 0,
                    "n_stale_snapshot": 0, "n_gap_tables": 1, "n_gap_days": 1,
                    "n_ok": 11, "n_info": 14, "n_no_data": 0},
    }
    fresh.print_report(report)
    out = capsys.readouterr().out
    assert "表内缺口" in out
    assert "fund_flow_daily" in out and "2026-10-23" in out
    assert "退出码 0" in out, "缺口不得把退出码抬起来"


# ══════════════ 8. 同进程连接冲突（Streamlit 里「无法只读打开」的真因） ══════════════
# 🔴 证伪力：把 _CONFIG_CONFLICT_HINTS 删掉 → test_inspect_db_reuses_existing_connection 红；
#           把 finally 改回无条件 con.close() → test_inspect_db_does_not_close_caller_connection 红。

def _mk_cal_db(tmp_path, name):
    duckdb = pytest.importorskip("duckdb")
    path = tmp_path / name
    con = duckdb.connect(str(path))            # read-write，模拟 Streamlit 单例
    con.execute("CREATE TABLE daily_kline(symbol VARCHAR, trade_date DATE)")
    con.execute("INSERT INTO daily_kline VALUES ('600000', DATE '2026-09-30')")
    return con, path


def test_same_file_handles_different_spellings(tmp_path):
    p = tmp_path / "a.duckdb"
    p.write_bytes(b"")
    assert fresh._same_file(p, p)
    assert fresh._same_file(str(p), p.resolve())


def test_inspect_db_reuses_existing_connection(tmp_path, monkeypatch):
    """同进程已有 read-write 连接时，只读连接会被 DuckDB 拒绝 —— 必须复用既有连接。

    这正是界面报「无法只读打开数据库：...different configuration...」的真因：
    不是别的进程占库，而是应用自己在同一进程里握着另一个配置的连接。
    """
    con, path = _mk_cal_db(tmp_path, "conflict.duckdb")
    try:
        import config
        import data.database as dbmod
        monkeypatch.setattr(config, "DB_PATH", str(path))
        monkeypatch.setattr(dbmod, "get_connection", lambda *a, **k: con)

        report = fresh.inspect_db(path)          # 不得抛 DatabaseUnavailableError
        assert report["base_date"] == "2026-09-30"
        assert report["summary"]["n_tables"] == len(fresh.TABLE_SPECS)
    finally:
        con.close()


def test_inspect_db_does_not_close_caller_connection(tmp_path):
    """复用调用方连接时不得替你关掉（否则 Streamlit 会话后续全崩）。"""
    con, path = _mk_cal_db(tmp_path, "keep.duckdb")
    try:
        fresh.inspect_db(path, con=con)
        assert con.execute("SELECT count(*) FROM daily_kline").fetchone()[0] == 1
    finally:
        con.close()


def test_conflict_without_reusable_connection_still_raises(tmp_path, monkeypatch):
    """拿不到可复用连接时必须照常报错 —— 不许把真故障吞成「成功」。"""
    con, path = _mk_cal_db(tmp_path, "nofb.duckdb")
    try:
        import config
        import data.database as dbmod
        monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "other.duckdb"))
        monkeypatch.setattr(dbmod, "get_connection", lambda *a, **k: con)
        with pytest.raises(fresh.DatabaseUnavailableError):
            fresh.inspect_db(path)
    finally:
        con.close()


def test_northbound_specs_carry_gap_note():
    """北向表在港股休市日天然无数据（2026-10-19 重阳节）—— 缺口必须带说明，
    否则每天都会误报一次「缺 10-19」，狼来了会让真缺口失敏。"""
    specs = {s.table: s for s in fresh.TABLE_SPECS}
    for t in ("northbound_flow", "northbound_summary"):
        note = specs[t].gap_note
        assert note and "港股" in note, f"{t} 缺少港股休市说明：{note!r}"


def test_report_prints_gap_note(capsys):
    """缺口说明要真的印出来，不能只存在 spec 里。"""
    report = {
        "db": "x.duckdb", "checked_at": "2026-10-26T00:00:00",
        "base_date": "2026-10-23", "n_trading_days": 1265,
        "calendar_first": "2021-08-02", "calendar_last": "2026-10-23",
        "rows": [], "violations": [], "off_calendar": [], "stale_snapshot": [],
        "gaps": [{"table": "northbound_flow", "missing": ["2026-10-19"],
                  "note": "港股休市日"}],
        "exit_code": 0,
        "summary": {"n_tables": 25, "n_violations": 0, "n_off_calendar": 0,
                    "n_stale_snapshot": 0, "n_gap_tables": 1, "n_gap_days": 1,
                    "n_ok": 11, "n_info": 14, "n_no_data": 0},
    }
    fresh.print_report(report)
    out = capsys.readouterr().out
    assert "港股休市日" in out, f"缺口说明未打印：{out[-400:]!r}"


if __name__ == "__main__":       # pragma: no cover - 手动自检入口
    import subprocess
    raise SystemExit(subprocess.call([sys.executable, "-m", "pytest", __file__, "-q"]))
