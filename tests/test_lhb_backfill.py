"""M16 —— 龙虎榜逐日回补（``tools/sync_market_extras._run_lhb``）防回退守卫。

**零网络、零生产库**：``data.database.get_connection`` 与 ``data.lhb.get_lhb_daily``
全部 monkeypatch 成桩（按**模块路径**替换属性，见 :func:`_install`）。

背景（真实缺口）
----------------
18:00 计划任务里 ``lhb`` 恒 SKIP：龙虎榜盘后才发布，跑任务时当日页常为空
（新浪页面 0 张表 → akshare 内部 ``big_df["股票代码"]`` 抛 KeyError → 空表）。
若只取 today，该日**永久缺失**（次日只取次日）。实测库内 7 个交易日缺口：
``09-21/22/23/24``、``09-29``、``10-08``、``10-12``。

统一回补规则（``_run_lhb``）
----------------------------
    recent   = 日历[-_LHB_BACKFILL_MAX_DAYS:]        # 最近 30 个交易日
    existing = lhb_daily 已有 trade_date 集合
    todo     = [d for d in recent if d not in existing]

* 表为空 → ``todo`` = 窗口内全部（≤30）；
* 历史有空洞 → 只补缺的那些；
* ``todo`` 为空 → **零请求**。

🔴 证伪力映射（把下列实现回退，对应断言必变红 —— 请勿删除这些用例）
------------------------------------------------------------------
* 把 ``d not in existing`` 退回 ``d > last``（``last = MAX(trade_date)``）
  → ``test_backfills_historical_holes`` 变红（MAX 之前的 6 个空洞不再被补，只补 10-12）。
* 去掉 ``calendar[-_LHB_BACKFILL_MAX_DAYS:]`` 窗口（改用全部日历）
  → ``test_empty_table_caps_at_30_recent`` 与 ``test_out_of_window_hole_not_swept`` 变红。
"""
from __future__ import annotations

import sys
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import data.database as dbmod  # noqa: E402
import data.lhb as lhb  # noqa: E402
import tools.sync_market_extras as sync  # noqa: E402

# ────────────────────────── 真实库内日历（取自 daily_kline） ──────────────────────────

# 用户圈定的 7 个缺口日所在窗口（09-21 ~ 10-12）。注意：这只是**窗口**，
# 真实日历更早的日子同样可能缺（那些更早的缺口按设计只在 30 天窗口内才补）。
_CAL = [
    date(2026, 9, 21), date(2026, 9, 22), date(2026, 9, 23), date(2026, 9, 24),
    date(2026, 9, 28), date(2026, 9, 29), date(2026, 9, 30),
    date(2026, 10, 8), date(2026, 10, 9), date(2026, 10, 12),
]
# 库内 lhb_daily 实存日期（MAX = 2026-10-09，落在历史中段）。
_EXISTING = [date(2026, 9, 28), date(2026, 9, 30), date(2026, 10, 9)]
# 窗口内期望回补的 7 个缺口日（= _CAL - _EXISTING）。
_HOLES = [
    date(2026, 9, 21), date(2026, 9, 22), date(2026, 9, 23), date(2026, 9, 24),
    date(2026, 9, 29), date(2026, 10, 8), date(2026, 10, 12),
]


# ────────────────────────── 桩 ──────────────────────────

class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _FakeConn:
    """按 SQL 文本分派的假连接（含 ``daily_kline`` → 日历；含 ``lhb_daily`` → 已有日）。"""

    def __init__(self, calendar, existing):
        self._calendar = list(calendar)
        self._existing = list(existing)
        self.closed = False
        self.read_only = None

    def execute(self, sql, params=None):
        if "daily_kline" in sql:
            return _FakeResult([(d,) for d in self._calendar])
        if "lhb_daily" in sql:
            return _FakeResult([(d,) for d in self._existing])
        raise AssertionError(f"未预期的 SQL: {sql!r}")

    def close(self):
        self.closed = True


def _install(monkeypatch, calendar, existing, fetch=None):
    """打桩 ``get_connection`` + ``get_lhb_daily``，返回 ``(calls, conn)``。

    🔴 按**模块路径**替换属性：``_run_lhb`` 在函数体内 ``import data.database as dbmod``
    / ``import data.lhb as m`` 后再取属性，故改这两个模块的模块属性即可生效。
    打桩字符串写法 ``"tests.xxx.fn"`` 在部分环境会 ModuleNotFoundError，故用模块对象。
    """
    calls: list[str] = []
    conn = _FakeConn(calendar, existing)

    def _fake_get_connection(read_only=False):
        conn.read_only = read_only
        return conn

    def _fake_get_lhb_daily(date=None, force_refresh=False):
        calls.append(date)
        if fetch is not None:
            return fetch(date)
        return pd.DataFrame({"code": ["600000"]})

    monkeypatch.setattr(dbmod, "get_connection", _fake_get_connection)
    monkeypatch.setattr(lhb, "get_lhb_daily", _fake_get_lhb_daily)
    return calls, conn


def _ymd(d) -> str:
    return d.strftime("%Y%m%d")


# ────────────────────────── 1. 历史空洞全部补齐 ──────────────────────────

def test_backfills_historical_holes(monkeypatch):
    """库内有 ``{09-28,09-30,10-09}``、日历含 ``09-21..10-12`` → 恰好补 7 个缺口日。

    证伪点：把 ``d not in existing`` 退回 ``d > last``（last=MAX=10-09）
    → 只剩 10-12 一天 → 红。
    """
    calls, _ = _install(monkeypatch, _CAL, _EXISTING)

    sync._run_lhb(None, "2026-10-12")

    assert calls == [_ymd(d) for d in _HOLES], f"回补日不符：{calls}"
    assert len(calls) == 7
    for d in _EXISTING:                                # 已在库内的日子绝不重取
        assert _ymd(d) not in calls, f"重取了已有日 {d}"


# ────────────────────────── 2. 无缺口 → 零请求 ──────────────────────────

def test_no_gap_makes_no_request(monkeypatch):
    """日历内每一天都已有 → ``todo`` 为空 → **一次 fetch 都不该发起**。"""
    calls, _ = _install(monkeypatch, _CAL, _CAL)

    out = sync._run_lhb(None, "2026-10-12")

    assert calls == [], "无缺口仍发起了请求"
    assert out == []


# ────────────────────────── 3. 表为空 → 窗口上限 30，且取最近 30 ──────────────────────────

def test_empty_table_caps_at_30_recent(monkeypatch):
    """``lhb_daily`` 为空 + 日历 40 天 → 恰好取**最近 30** 个交易日（不是最前 30）。

    证伪点：去掉 ``calendar[-_LHB_BACKFILL_MAX_DAYS:]`` 窗口 → 取全部 40 → 红。
    """
    cal = [date(2026, 1, 1) + timedelta(days=i) for i in range(40)]
    calls, _ = _install(monkeypatch, cal, [])

    sync._run_lhb(None, "2026-02-09")

    assert len(calls) == 30, f"应恰取 30 天，实得 {len(calls)}"
    assert calls == [_ymd(d) for d in cal[-30:]], "未取最近 30 天"
    assert calls[0] == _ymd(cal[10]), "取的不是最后 30 天（疑似取成最前 30）"


# ────────────────────────── 4. 窗口外的空洞不横扫 ──────────────────────────

def test_out_of_window_hole_not_swept(monkeypatch):
    """日历 60 天、**第 1 天缺**、其余齐 → 窗口（最近 30 天）内无缺口 → 零请求。

    证伪点：去掉 30 天窗口 → 会去补第 1 天（窗口外空洞）→ 1 次调用 → 红。
    """
    cal = [date(2026, 1, 1) + timedelta(days=i) for i in range(60)]
    existing = cal[1:]                                  # cal[0] 缺，但它在窗口之外

    calls, _ = _install(monkeypatch, cal, existing)
    out = sync._run_lhb(None, "2026-03-01")

    assert calls == [], "窗口外的空洞被横扫了（应只补最近 30 天内的缺口）"
    assert out == []


# ────────────────────────── 5. 单日失败不拖垮其余日 ──────────────────────────

def test_one_day_failure_does_not_abort(monkeypatch):
    """某日抛异常 → 其余日照常取完，且结果能看出是哪天失败。"""
    bad = date(2026, 9, 22)

    def fetch(ymd):
        if ymd == _ymd(bad):
            raise RuntimeError("upstream boom")
        return pd.DataFrame({"code": ["600000"]})

    calls, _ = _install(monkeypatch, _CAL, _EXISTING, fetch=fetch)

    out = sync._run_lhb(None, "2026-10-12")

    assert calls == [_ymd(d) for d in _HOLES], "单日失败中断了其余日"
    by_date = {r["date"]: r for r in out}
    assert "error" in by_date[bad.isoformat()], "失败日未在结果里留痕"
    ok = [r for r in out if "error" not in r]
    assert len(ok) == len(_HOLES) - 1, "其余日应全部成功"


if __name__ == "__main__":       # pragma: no cover - 手动自检入口
    print("运行: pytest -k lhb_backfill")
