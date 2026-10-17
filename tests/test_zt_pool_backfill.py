"""M17 —— 涨停池逐日回补（``tools/sync_market_extras._run_zt_pool``）防回退守卫。

**零网络、零生产库**：``data.database.get_connection`` 与 ``data.zt_pool.get_zt_pool``
全部 monkeypatch 成桩（按**模块路径**替换属性）。

背景（真实缺口，2026-10-17 实测）
--------------------------------
``sync_market_extras.py`` 的 ``ITEMS`` 里**从来没有 zt_pool** —— 涨停池唯一的写入
路径是用户手动打开 UI 的「涨停」页（``get_zt_pool``）。于是 18:00 每日链路跑完，
新鲜度巡检恒报 ``zt_pool_daily: lag=4 > 阈值 2``（库内最新 2026-10-12）。

修复 = 把 zt_pool 注册为 ``RefreshItem`` 并按「缺失集合」逐日回补（同 ``_run_lhb``）：

    recent   = 日历[-_ZT_BACKFILL_MAX_DAYS:]
    existing = zt_pool_daily 中 pool_type='zt' 的 trade_date 集合
    todo     = [d for d in recent if d not in existing]

🔴 只补 ``zt``：``strong``/``broken`` 上游无 date 参数（只能取当天）；``previous``
可由 zt + daily_kline 推导，不落库。

🔴 证伪力映射（把下列实现回退，对应断言必变红 —— 请勿删除这些用例）
------------------------------------------------------------------
* 从 ``sync.ITEMS`` 里删掉 zt_pool（回到「没有每日刷新路径」的原始缺陷）
  → ``test_zt_pool_registered_in_items`` 变红。
* 去掉 ``existing`` 的 ``pool_type = 'zt'`` 过滤（把「只有 previous 的日期」当已有）
  → ``test_previous_only_date_still_backfilled`` 变红（该日永久漏补）。
* 把 ``d not in existing`` 退回 ``d > last``（``last = MAX(trade_date)``）
  → ``test_backfills_historical_holes`` 变红（MAX 之前的空洞不再被补）。
* 去掉 ``calendar[-_ZT_BACKFILL_MAX_DAYS:]`` 窗口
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
import data.zt_pool as ztmod  # noqa: E402
import tools.sync_market_extras as sync  # noqa: E402

# ────────────────────────── 合成日历（含 2026-10-13..16 四个真实缺口日） ──────────────────────────

_CAL = [
    date(2026, 9, 21), date(2026, 9, 22), date(2026, 9, 23), date(2026, 9, 24),
    date(2026, 9, 25), date(2026, 9, 28), date(2026, 9, 29), date(2026, 9, 30),
    date(2026, 10, 8), date(2026, 10, 9), date(2026, 10, 12),
    date(2026, 10, 13), date(2026, 10, 14), date(2026, 10, 15), date(2026, 10, 16),
]
# 库内 zt 类型实存日期（2026-10-17 实测口径：最新 10-12）。
_EXISTING_ZT = [
    date(2026, 9, 28), date(2026, 9, 29),
    date(2026, 10, 8), date(2026, 10, 9), date(2026, 10, 12),
]
# 09-25 只有 previous 行（模拟「某日只有 previous」）——该日仍必须补 zt。
_PREVIOUS_ONLY = date(2026, 9, 25)
_EXISTING_ROWS = [(d, "zt") for d in _EXISTING_ZT] + [(_PREVIOUS_ONLY, "previous")]
# 期望回补日 = 日历 - zt 已有日（09-25 不在 _EXISTING_ZT 中，故包含在内）。
_HOLES = [d for d in _CAL if d not in _EXISTING_ZT]


# ────────────────────────── 桩 ──────────────────────────

class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _FakeConn:
    """按 SQL 文本分派的假连接；``zt_pool_daily`` 查询**模拟 WHERE pool_type='zt'**。"""

    def __init__(self, calendar, existing_rows):
        self._calendar = list(calendar)
        self._existing = list(existing_rows)
        self.closed = False
        self.read_only = None

    def execute(self, sql, params=None):
        if "daily_kline" in sql:
            return _FakeResult([(d,) for d in self._calendar])
        if "zt_pool_daily" in sql:
            rows = self._existing
            if "pool_type = 'zt'" in sql:              # 模拟 SQL 的 WHERE 过滤
                rows = [r for r in rows if r[1] == "zt"]
            return _FakeResult([(r[0],) for r in rows])
        raise AssertionError(f"未预期的 SQL: {sql!r}")

    def close(self):
        self.closed = True


def _install(monkeypatch, calendar, existing_rows, fetch=None):
    """打桩 ``get_connection`` + ``get_zt_pool``，返回 ``(calls, conn)``。"""
    calls: list[str] = []
    conn = _FakeConn(calendar, existing_rows)

    def _fake_get_connection(read_only=False):
        conn.read_only = read_only
        return conn

    def _fake_get_zt_pool(date=None, force_refresh=False):
        calls.append(date)
        assert force_refresh is True, "回补必须 force_refresh=True（否则 DB 新鲜即返回、永远补不上）"
        if fetch is not None:
            return fetch(date)
        return pd.DataFrame({"code": ["600000"]})

    monkeypatch.setattr(dbmod, "get_connection", _fake_get_connection)
    monkeypatch.setattr(ztmod, "get_zt_pool", _fake_get_zt_pool)
    return calls, conn


def _ymd(d) -> str:
    return d.strftime("%Y%m%d")


# ────────────────────────── 0. 注册守卫（根因：ITEMS 里没有它） ──────────────────────────

def test_zt_pool_registered_in_items():
    """🔴 承重用例：zt_pool 必须在 ``ITEMS`` 里、非交易日门槛为 False、写库函数被计数。

    证伪点 = 从 ``ITEMS`` 删掉 zt_pool（恢复原始缺陷）→ 红。
    """
    by_key = {it.key: it for it in sync.ITEMS}
    assert "zt_pool" in by_key, "zt_pool 未注册进 ITEMS —— 每日链路又不会刷新涨停池了"
    it = by_key["zt_pool"]
    assert it.table == "zt_pool_daily"
    assert it.date_col == "trade_date"
    assert it.requires_trading_day is False, (
        "涨停池回补必须在非交易日继续跑（周末补周五），门槛应为 False"
    )
    assert "insert_zt_pool" in it.insert_names
    assert "insert_zt_pool" in sync._INSERT_FNS, (
        "insert_zt_pool 不在 _INSERT_FNS ⇒ dry-run 拦不住、写入行数也统计不到"
    )


# ────────────────────────── 1. 历史空洞全部补齐 ──────────────────────────

def test_backfills_historical_holes(monkeypatch):
    """已有 5 个 zt 日 + 日历 15 日 → 恰好补其余 10 日（含 10-13..10-16 真实缺口）。

    证伪点：``d not in existing`` 退回 ``d > last``（last=10-12）→ 只补 4 日 → 红。
    """
    calls, conn = _install(monkeypatch, _CAL, _EXISTING_ROWS)

    out = sync._run_zt_pool(None, "2026-10-17")

    assert calls == [_ymd(d) for d in _HOLES], f"回补日不符：{calls}"
    assert len(calls) == len(_HOLES)
    for d in _EXISTING_ZT:                             # 已有 zt 日绝不重取
        assert _ymd(d) not in calls, f"重取了已有 zt 日 {d}"
    assert conn.read_only is True, "读日历/已有日必须用只读连接"
    assert conn.closed is True, "读完必须关连接（单例 close 为 no-op 也要显式关）"
    assert len(out) == len(_HOLES)


# ────────────────────────── 2. 「只有 previous」的日期仍须补 zt ──────────────────────────

def test_previous_only_date_still_backfilled(monkeypatch):
    """🔴 承重用例（zt 独有）：09-25 只有 ``previous`` 行 → 仍必须补它的 ``zt``。

    证伪点：去掉 SQL 的 ``pool_type = 'zt'`` 过滤 → 09-25 被误判为已有 → 红。
    """
    calls, _ = _install(monkeypatch, _CAL, _EXISTING_ROWS)

    sync._run_zt_pool(None, "2026-10-17")

    assert _ymd(_PREVIOUS_ONLY) in calls, (
        "09-25 只有 previous 行，zt 仍缺失 —— 被 pool_type 过滤救回，否则永久漏补"
    )


# ────────────────────────── 3. 无缺口 → 零请求 ──────────────────────────

def test_no_gap_makes_no_request(monkeypatch):
    """日历内每个交易日都已有 zt → ``todo`` 为空 → 一次 fetch 都不发。"""
    existing = [(d, "zt") for d in _CAL]
    calls, _ = _install(monkeypatch, _CAL, existing)

    out = sync._run_zt_pool(None, "2026-10-17")

    assert calls == [], "无缺口仍发起了请求"
    assert out == []


# ────────────────────────── 4. 表为空 → 窗口上限 30，且取最近 30 ──────────────────────────

def test_empty_table_caps_at_30_recent(monkeypatch):
    """表为空 + 日历 40 天 → 恰好取**最近 30** 个交易日（不是最前 30）。

    证伪点：去掉 ``calendar[-_ZT_BACKFILL_MAX_DAYS:]`` 窗口 → 取全部 40 → 红。
    """
    cal = [date(2026, 1, 1) + timedelta(days=i) for i in range(40)]
    calls, _ = _install(monkeypatch, cal, [])

    sync._run_zt_pool(None, "2026-02-09")

    assert len(calls) == 30, f"应恰取 30 天，实得 {len(calls)}"
    assert calls == [_ymd(d) for d in cal[-30:]], "未取最近 30 天"
    assert calls[0] == _ymd(cal[10]), "取的不是最后 30 天（疑似取成最前 30）"


# ────────────────────────── 5. 窗口外的空洞不横扫 ──────────────────────────

def test_out_of_window_hole_not_swept(monkeypatch):
    """日历 60 天、第 1 天缺、其余齐 → 窗口内无缺口 → 零请求。"""
    cal = [date(2026, 1, 1) + timedelta(days=i) for i in range(60)]
    existing = [(d, "zt") for d in cal[1:]]            # cal[0] 缺，但在窗口之外

    calls, _ = _install(monkeypatch, cal, existing)
    out = sync._run_zt_pool(None, "2026-03-01")

    assert calls == [], "窗口外的空洞被横扫了（应只补最近 30 天内的缺口）"
    assert out == []


# ────────────────────────── 6. 单日失败不拖垮其余日 ──────────────────────────

def test_one_day_failure_does_not_abort(monkeypatch):
    """某日抛异常 → 其余日照常取完，且结果里能看出是哪天失败。"""
    bad = date(2026, 10, 14)

    def fetch(ymd):
        if ymd == _ymd(bad):
            raise RuntimeError("upstream boom")
        return pd.DataFrame({"code": ["600000"]})

    calls, _ = _install(monkeypatch, _CAL, _EXISTING_ROWS, fetch=fetch)

    out = sync._run_zt_pool(None, "2026-10-17")

    assert calls == [_ymd(d) for d in _HOLES], "单日失败中断了其余日"
    by_date = {r["date"]: r for r in out}
    assert "error" in by_date[bad.isoformat()], "失败日未在结果里留痕"
    ok = [r for r in out if "error" not in r]
    assert len(ok) == len(_HOLES) - 1, "其余日应全部成功"


if __name__ == "__main__":       # pragma: no cover - 手动自检入口
    print("运行: pytest -k zt_pool_backfill")
