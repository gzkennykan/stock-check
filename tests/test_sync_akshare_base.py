"""akshare 取数基准回归测试（2026-09-21）。

背景
----
`data/sync.py::sync_daily` 原本用「今天 − N 天」的**日历窗口**作 akshare 取数基准，
于是周末/节假日会把最近 N 天**已存在**的行整批取回，再逐字覆写库里由本地 gbbq
算出的前复权价（`insert_kline` 不做任何换算，只改 `source`）——
实测已污染 09-15~09-18 四个交易日（全库 `source='akshare'` 恰好 19,765 行）。

现改为「该股**库内最新日**」为基准（显式 `--since` 除外），并新增
`--skip-closed`（周末直接跳过 akshare 步骤，默认关闭，仅计划任务传）。

本文件全部打桩：不建 DuckDB 连接、不联网、不依赖真实行情。
"""
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import data.database as dbmod  # noqa: E402
import data.sync as syncmod  # noqa: E402


# 模块导入时的**真实**取数函数。env fixture 会把它打桩掉；需要验证真实过滤逻辑的
# 用例必须显式恢复它（否则就是「打桩打过头」的假测试）。
_REAL_FETCH = syncmod._fetch_latest_from_akshare


def _df(dates):
    """构造最小可用日线 DataFrame（DatetimeIndex + OHLCV 列）。"""
    return pd.DataFrame(
        {"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 100},
        index=pd.to_datetime(dates),
    )


@pytest.fixture
def env(monkeypatch):
    """隔离环境：记录「传给 akshare 的基准日期」与「所有写入」。"""
    state = {"bases": [], "inserts": [], "latest": {}, "fetch": {}}

    monkeypatch.setattr(syncmod, "_get_latest_date_for_symbol",
                        lambda sym: state["latest"].get(sym))

    def _fake_fetch(symbol, since_date):
        state["bases"].append((symbol, since_date))
        return state["fetch"].get(symbol)

    monkeypatch.setattr(syncmod, "_fetch_latest_from_akshare", _fake_fetch)

    def _fake_insert(sym, df, source="tdx"):
        state["inserts"].append((sym, len(df), source))
        return len(df)

    def _fake_insert_batch(records):
        for rec in records:
            state["inserts"].append((rec["symbol"], len(rec["df"]), rec["source"]))
        return sum(len(r["df"]) for r in records)

    # sync_daily 在函数体内 `from .database import insert_kline, insert_kline_batch`，
    # 因此打桩模块属性即可生效（调用时才解析名字）。
    monkeypatch.setattr(dbmod, "insert_kline", _fake_insert)
    monkeypatch.setattr(dbmod, "insert_kline_batch", _fake_insert_batch)
    return state


# ─────────────────────── 核心：取数基准是「库内最新日」 ───────────────────────

def test_base_is_db_latest_not_calendar_window(env):
    """库内最新 09-18（周五）→ 基准必须是 09-18，而不是「今天 − N 天」。"""
    env["latest"]["600000"] = "2026-09-18"
    env["fetch"]["600000"] = None  # 周末：没有比 09-18 更新的数据

    res = syncmod.sync_daily(["600000"], n_days=3)

    assert env["bases"] == [("600000", "2026-09-18")], \
        f"基准应为库内最新日，实际 {env['bases']}"
    assert env["inserts"] == [], "没有任何可写数据时不得写入"
    assert res["skipped"] == 1 and res["updated"] == 0 and res["new_rows"] == 0


def test_no_overwrite_when_db_current(env, monkeypatch):
    """★ 回归主用例（端到端）：库已最新时，**真实过滤逻辑**必须把旧行挡在门外。

    🔴 这里不能把 `_fetch_latest_from_akshare` 打桩成固定返回 None —— 那样真实
    过滤（严格 `> base`）根本不会执行，即便过滤逻辑回归、旧行重新流进来，用例
    照样是绿的（假测试）。所以改为：恢复真实取数函数 + 注入假 akshare 模块，
    让「基准 → 过滤 → 入库」整条链路真跑一遍。
    旧实现下 base = 今天 − 6 天 → 09-16/17/18 全部通过过滤 → 三行旧数据被覆写。
    """
    monkeypatch.setattr(syncmod, "_fetch_latest_from_akshare", _REAL_FETCH)
    env["latest"]["600000"] = "2026-09-18"
    fake = _FakeAk({
        "date": ["2026-09-16", "2026-09-17", "2026-09-18", "2026-09-21"],
        "open": [1, 1, 1, 1], "high": [1, 1, 1, 1], "low": [1, 1, 1, 1],
        "close": [1, 1, 1, 1], "volume": [1, 1, 1, 1],
    })
    monkeypatch.setitem(sys.modules, "akshare", fake)

    res = syncmod.sync_daily(["600000"], n_days=3)

    # 基准确实取的是「库内最新日」——由真实函数发出的 start_date 反证
    assert fake.calls[0][1] == "20260918", f"start_date 应为库内最新日: {fake.calls}"
    # 只有 09-21 能入库；09-16/17/18 被 `> 2026-09-18` 挡住
    assert env["inserts"] == [("600000", 1, "akshare")], \
        f"只有 09-21 一行应入库，实际 {env['inserts']}"
    assert res["updated"] == 1 and res["new_rows"] == 1


def test_new_trading_day_is_still_written(env):
    """库内最新 09-17 → 09-18 的新 K 线仍必须正常入库（不能把功能改死）。"""
    env["latest"]["600000"] = "2026-09-17"
    env["fetch"]["600000"] = _df(["2026-09-18"])

    res = syncmod.sync_daily(["600000"], n_days=3)

    assert env["bases"] == [("600000", "2026-09-17")]
    assert env["inserts"] == [("600000", 1, "akshare")], env["inserts"]
    assert res["updated"] == 1 and res["new_rows"] == 1 and res["errors"] == []


def test_symbol_without_db_data_still_gets_history(env):
    """库内完全没有该股（latest=None）→ 必须仍然同步（回退到某个近期起点）。

    只断言**行为**（拿到近期历史并入库），不钉死 `n_days + 3` 这个实现常量 ——
    钉常量属实现细节，改常量不该让测试变红。
    """
    env["fetch"]["600000"] = _df(["2026-09-18"])

    res = syncmod.sync_daily(["600000"], n_days=2)

    base = env["bases"][0][1]
    today = datetime.now().strftime("%Y-%m-%d")
    assert isinstance(base, str) and len(base) == 10, base
    assert base < today, f"回退起点必须早于今天，实际 {base}"
    assert base >= (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d"), \
        f"回退起点不应过远：{base}"
    assert env["inserts"] == [("600000", 1, "akshare")]
    assert res["new_rows"] == 1


def test_explicit_since_is_honored(env):
    """显式 --since 必须原样作为基准（手工回填语义不被「库内最新日」吃掉）。"""
    env["latest"]["600000"] = "2026-09-18"
    env["fetch"]["600000"] = None

    syncmod.sync_daily(["600000"], since_date="2026-06-01")

    assert env["bases"] == [("600000", "2026-06-01")], env["bases"]


def test_explicit_since_still_refetches_existing_rows(env):
    """显式 --since 是**刻意保留的覆写路径**：允许重取并覆盖区间内已有行。

    这是本轮修复后唯一剩下的覆写入口，只应由人工显式触发。把它钉在测试里，
    将来若有人误把 `--since` 接进自动化（例如写进 sync_daily.bat），行为变化
    会立刻暴露，而不是等到某个周末悄悄污染数据。
    """
    env["latest"]["600000"] = "2026-09-18"
    env["fetch"]["600000"] = _df(["2026-09-17", "2026-09-18"])

    res = syncmod.sync_daily(["600000"], since_date="2026-06-01")

    assert env["bases"] == [("600000", "2026-06-01")]
    assert env["inserts"] == [("600000", 2, "akshare")], \
        "显式 --since 下重取并覆盖已有行是预期行为"
    assert res["new_rows"] == 2


# ─────────────────────── 真实取数函数的严格过滤（独立验证） ───────────────────────

class _FakeAk:
    """最小 akshare 替身：只实现 stock_zh_a_daily。"""

    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def stock_zh_a_daily(self, symbol, start_date, end_date, adjust):
        self.calls.append((symbol, start_date, end_date, adjust))
        return pd.DataFrame(self.rows)


def test_real_fetch_is_strictly_after_since(monkeypatch):
    """`_fetch_latest_from_akshare` 必须严格 `> since_date`（与基准语义联动）。"""
    fake = _FakeAk({
        "date": ["2026-09-17", "2026-09-18"],
        "open": [1, 1], "high": [1, 1], "low": [1, 1],
        "close": [1, 1], "volume": [1, 1],
    })
    monkeypatch.setitem(sys.modules, "akshare", fake)

    # 基准 = 库内最新日 09-18 → 严格大于 → 空 → None
    assert syncmod._fetch_latest_from_akshare("600000", "2026-09-18") is None
    # 基准 = 09-17 → 恰好取回 09-18 一行
    got = syncmod._fetch_latest_from_akshare("600000", "2026-09-17")
    assert got is not None and list(got.index.strftime("%Y-%m-%d")) == ["2026-09-18"]


# ─────────────────────── --skip-closed ───────────────────────

@pytest.mark.parametrize("day,expected", [
    ("2026-09-19", True),   # 周六
    ("2026-09-20", True),   # 周日
    ("2026-09-18", False),  # 周五
    ("2026-09-21", False),  # 周一
])
def test_is_closed_day_only_weekends(day, expected):
    y, m, d = (int(x) for x in day.split("-"))
    assert syncmod.is_closed_day(datetime(y, m, d)) is expected


def _run_main(monkeypatch, argv, closed, calls):
    monkeypatch.setattr(sys, "argv", ["data.sync"] + argv)
    monkeypatch.setattr(syncmod, "is_closed_day", lambda dt=None: closed)
    monkeypatch.setattr(syncmod, "sync_daily",
                        lambda *a, **k: calls.append("sync_daily") or
                        {"updated": 0, "skipped": 0, "errors": [], "new_rows": 0})
    monkeypatch.setattr(dbmod, "get_db_stats",
                        lambda: {"stock_count": 0, "total_rows": 0, "max_date": "-"})
    syncmod._main()


def test_cli_skip_closed_skips_on_weekend(monkeypatch):
    calls = []
    _run_main(monkeypatch, ["--source", "akshare", "--skip-closed"], True, calls)
    assert calls == [], "--skip-closed 在周末不得调用 sync_daily"


def test_cli_skip_closed_still_runs_on_weekday(monkeypatch):
    calls = []
    _run_main(monkeypatch, ["--source", "akshare", "--skip-closed"], False, calls)
    assert calls == ["sync_daily"], "--skip-closed 在工作日必须照常同步"


def test_cli_default_has_no_skip_closed(monkeypatch):
    """默认（不传）行为不变：周末也会执行 akshare 步骤（只是基准为空集）。"""
    calls = []
    _run_main(monkeypatch, ["--source", "akshare"], True, calls)
    assert calls == ["sync_daily"], "未传 --skip-closed 时不得擅自跳过"
