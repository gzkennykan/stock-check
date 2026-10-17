# -*- coding: utf-8 -*-
"""M18 —— ``tools/backfill_lhb_deep.py`` 防回退守卫（**零网络、零生产库**）。

为什么需要这个工具（2026-10-17 实测）
------------------------------------
``sync_market_extras._run_lhb`` 只补**最近 30 个交易日**（每日链路的有意窗口）。
实测新浪 ``stock_lhb_detail_daily_sina`` 能回溯到 **2021 年**（2021-08-02 有 83 行、
2022-02-08 有 86 行、2025-10-10 有 86 行）⇒ 「30 天外 1226 天缺口」是**自设上限**。
一次性深度回补后 ``lhb_daily`` 34 天 → **1260 天 / 79,395 行（100%）**。

🔴 证伪力映射（把下列实现改坏，对应断言必变红 —— 请勿删除这些用例）
------------------------------------------------------------------
* 改用 ``lhb.get_lhb_daily``（会 merge 无 date 参数的 ggtj/jgmx → 前视污染）
  → ``test_never_calls_get_lhb_daily`` 变红。
* 逐日写库（丢掉按批 insert）→ ``test_batch_insert_is_single_call`` 变红
  （insert 调用次数从 2 暴增到 80）。
* 空日不再跳过写库 → ``test_empty_days_not_inserted`` 变红。
* 熔断阈值失效（无限重试）→ ``test_breaker_after_consecutive_errors`` 变红。
* 预算到点后仍写入半批 → ``test_budget_discards_partial_batch`` 变红。
* ``missing_dates`` 不再跳过日志里记为 empty 的日子
  → ``test_missing_dates_skips_recorded_empty`` 变红。
"""
from __future__ import annotations

import json
import sys
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import data.database as dbmod  # noqa: E402
import tools.backfill_lhb_deep as deep  # noqa: E402

_DAYS = [date(2021, 8, 2) + timedelta(days=i) for i in range(80)]


def _df(n: int = 3) -> pd.DataFrame:
    return pd.DataFrame({"code": [f"60000{i}" for i in range(n)],
                         "name": [f"股票{i}" for i in range(n)],
                         "close": [10.0] * n,
                         "pct_change": [1.0] * n,
                         "turnover": [1e8] * n,
                         "reason": ["涨幅偏离值达7%的证券"] * n})


# ───────────────────────── 1. 绝不走 get_lhb_daily（防前视污染） ─────────────────────────

def test_never_calls_get_lhb_daily(monkeypatch):
    """🔴 承重用例：深度回补只能调**日期精确**的取数，绝不调 get_lhb_daily。

    证伪点：把 fetch 换成 ``lhb.get_lhb_daily`` → 本用例红。
    """
    import data.lhb as lhb

    def _boom(*a, **k):
        raise AssertionError("深度回补不得调用 get_lhb_daily（ggtj/jgmx 无 date 参数，会贴错历史）")

    monkeypatch.setattr(lhb, "get_lhb_daily", _boom)

    calls, inserted = [], []

    def fetch(ymd):
        calls.append(ymd)
        return _df()

    def insert(df):
        inserted.append(df)
        return len(df)

    res = deep.backfill(_DAYS[:5], fetch=fetch, insert=insert, batch=40)

    assert calls == ["20210802", "20210803", "20210804", "20210805", "20210806"]
    assert len(inserted) == 1 and len(inserted[0]) == 15
    assert res == {"days": 5, "rows": 15, "empty": 0, "errors": [], "stopped": "done"}


def test_default_fetch_is_date_exact(monkeypatch):
    """🔴 承重用例（默认值守卫）：不传 fetch 时，默认取数必须是
    ``lhb._fetch_lhb_daily_sina``（日期精确），**不能**是 ``get_lhb_daily``。

    证伪点：把 backfill 里的默认 fetch 改成 ``lhb.get_lhb_daily`` → 本用例红
    （该桩直接抛 AssertionError）。
    """
    import data.lhb as lhb

    monkeypatch.setattr(lhb, "_fetch_lhb_daily_sina", lambda ymd: _df(1))
    monkeypatch.setattr(lhb, "get_lhb_daily", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("默认取数用了 get_lhb_daily —— 会把当前 5 日统计贴到历史行")))
    monkeypatch.setattr(dbmod, "insert_lhb_daily", lambda df: len(df))

    res = deep.backfill([date(2021, 8, 2)])

    assert res["rows"] == 1 and res["stopped"] == "done"


# ───────────────────────── 2. 按批写库（不是逐日） ─────────────────────────

def test_batch_insert_is_single_call():
    """80 天 / batch=40 → insert **恰好 2 次**（逐日写库会变成 80 次）。"""
    inserted = []

    def fetch(ymd):
        return _df(2)

    def insert(df):
        inserted.append(len(df))
        return len(df)

    res = deep.backfill(_DAYS, fetch=fetch, insert=insert, batch=40)

    assert len(inserted) == 2, f"insert 调用次数应为 2，实得 {len(inserted)}"
    assert inserted == [80, 80]
    assert res["rows"] == 160


# ───────────────────────── 3. 空日不写库、且记入日志 ─────────────────────────

def test_empty_days_not_inserted(tmp_path):
    log = tmp_path / "log.jsonl"
    inserted = []

    def fetch(ymd):
        return _df() if ymd.endswith("2") else pd.DataFrame()

    def insert(df):
        inserted.append(df)
        return len(df)

    res = deep.backfill(_DAYS[:5], fetch=fetch, insert=insert, batch=40, log_path=log)

    assert len(inserted) == 1, "空日被写进了库"
    assert res["empty"] == 4
    statuses = [json.loads(line)["status"] for line in log.read_text(encoding="utf-8").splitlines()]
    assert statuses.count("empty") == 4 and statuses.count("ok") == 1


# ───────────────────────── 4. 预算到点：丢弃半批、不写脏数据 ─────────────────────────

def test_budget_discards_partial_batch():
    """预算耗尽时**当前批整体丢弃**（下次重取），绝不写半批。"""
    t = {"v": 0.0}

    def clock():
        t["v"] += 100.0            # 每次调用推进 100s
        return t["v"]

    inserted = []
    res = deep.backfill(_DAYS[:10], fetch=lambda y: _df(),
                        insert=lambda df: inserted.append(len(df)) or len(df),
                        batch=10, max_seconds=250.0, clock=clock)

    assert res["stopped"] == "budget"
    assert inserted == [], f"预算到点仍写了半批：{inserted}"
    assert res["days"] >= 1


# ───────────────────────── 5. 连续失败熔断 ─────────────────────────

def test_breaker_after_consecutive_errors():
    def fetch(ymd):
        raise ConnectionError("模拟被限流")

    res = deep.backfill(_DAYS[:30], fetch=fetch, insert=lambda df: 0, batch=10)

    assert res["stopped"] == "breaker"
    assert len(res["errors"]) == deep._BREAKER_THRESHOLD
    assert res["rows"] == 0


# ───────────────────────── 6. 续跑：日志里记为 empty 的日子不再重试 ─────────────────────────

class _FakeConn:
    def __init__(self, calendar, have):
        self._cal, self._have = calendar, have
        self.closed = False

    def execute(self, sql, params=None):
        rows = ([(d,) for d in self._cal] if "daily_kline" in sql
                else [(d,) for d in self._have])
        return type("R", (), {"fetchall": lambda self_: rows})()

    def close(self):
        self.closed = True


def test_missing_dates_skips_recorded_empty(monkeypatch, tmp_path):
    log = tmp_path / "log.jsonl"
    log.write_text(json.dumps({"date": "2021-08-03", "status": "empty"}) + "\n",
                   encoding="utf-8")
    conn = _FakeConn(calendar=[date(2021, 8, 2), date(2021, 8, 3), date(2021, 8, 4)],
                     have=[date(2021, 8, 2)])
    monkeypatch.setattr(dbmod, "get_connection", lambda read_only=False: conn)

    out = deep.missing_dates(log)

    assert out == [date(2021, 8, 4)], (
        "08-03 在日志里已记为 empty，重跑不该再打一次空请求"
    )
    assert conn.closed is True
