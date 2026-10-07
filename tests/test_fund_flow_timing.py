"""``data/fund_flow.py`` 资金流快照**时点与归属日**判定的可证伪测试。

背景（要治的病）
----------------
旧实现用 ``datetime.now()`` 当归属日，且「当天只写第一次」：
  * 周末 / 节假日打开应用 → 写出**非交易日**日期；
  * 盘中（如 09:35）打开 → 落库**未收盘脏快照**，此后当天任何刷新都被 skip，
    **收盘后也刷不回来**。

新实现把「是否应写入」「归属日取哪天」抽成纯函数 :func:`decide_snapshot_write`，
本文件主测这个纯函数；另补一个 ``force`` 无基准日的守卫用例（同样不碰库、不联网：
``get_latest_trading_date`` 被钉成 ``None``，抓取/写入换成会抛错的哨兵）。集成行为
（覆盖写入）由 ``insert_fund_flow_snapshot`` 的 ``INSERT OR REPLACE`` 保证，本仓已有守卫。

🔴 证伪力映射（把被测实现改坏，下列断言必变红）
------------------------------------------------
* 让 ``decide_snapshot_write`` 恒返回 ``(True, ...)``（退回「总是写」）
    → ``test_intraday_does_not_write``、``test_empty_base_does_not_write`` 变红。
* 让它恒返回 ``(False, ...)``（退回「当天只写一次」式保守）
    → ``test_close_writes_when_base_is_today`` 变红。
* 把 ``base_date == today`` 判成 ``base_date <= today``（丢了「已收盘」这一必要约束）
    → ``test_intraday_does_not_write`` 变红（盘中 base=昨天 也会被写成「要写」）。
* 去掉 ``base_date is None`` 的分支（凭空造归属日）
    → ``test_empty_base_does_not_write`` 变红。
* 未来日期不拦（``base_date > today`` 也写）
    → ``test_future_base_does_not_write`` 变红。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from data.fund_flow import decide_snapshot_write
import data.fund_flow as ff


def test_close_writes_when_base_is_today():
    """收盘后：库内最新交易日 == 今天 → 写，归属日即 base_date。"""
    should, reason = decide_snapshot_write("2026-10-01", "2026-10-01")
    assert should is True
    assert "2026-10-01" in reason


def test_intraday_does_not_write():
    """盘中：库内最新交易日停在昨天（< today）→ 不写，避免覆盖昨日收盘快照。"""
    should, reason = decide_snapshot_write("2026-09-30", "2026-10-01")
    assert should is False
    assert "2026-09-30" in reason and "2026-10-01" in reason


def test_weekend_does_not_write():
    """周末：库内最新交易日仍是周五（< 今天的周六）→ 不写，不产出非交易日日期。"""
    should, _ = decide_snapshot_write("2026-09-25", "2026-09-26")
    assert should is False


def test_empty_base_does_not_write():
    """空库：无基准日 → 不写（绝不凭空用 today 造归属日）。"""
    should, reason = decide_snapshot_write(None, "2026-10-01")
    assert should is False
    assert "基准" in reason


def test_future_base_does_not_write():
    """异常：库内出现未来交易日 → 不写（疑似库/时钟异常）。"""
    should, reason = decide_snapshot_write("2026-10-02", "2026-10-01")
    assert should is False
    assert "晚于" in reason


@pytest.mark.parametrize("base,today,expected", [
    ("2026-10-01", "2026-10-01", True),
    ("2026-09-30", "2026-10-01", False),
    ("2026-10-02", "2026-10-01", False),
])
def test_decision_matrix(base, today, expected):
    """判定矩阵（边界三态）：相等写、早于不写、晚于不写。"""
    assert decide_snapshot_write(base, today)[0] is expected


def test_force_without_base_date_skips(monkeypatch):
    """B3 守卫：``force=True`` 且库内**无交易日基准** → 不写库、status=skipped。

    ``force`` 是「强制重算」逃生口，但**不能**在 daily_kline 为空时凭空用 wall-clock
    造归属日（那正是非交易日脏数据的来源）。本用例把 ``get_latest_trading_date`` 钉成
    ``None``、并把抓取/写入都换成会抛错的哨兵——若实现退化回 ``target_date = today``，
    就会走到抓取/写入而触发哨兵 AssertionError，断言必红。
    """
    monkeypatch.setattr(ff, "get_latest_trading_date", lambda: None)

    def _boom(*_a, **_k):
        raise AssertionError("force 且无基准日时不得抓取或写库")

    monkeypatch.setattr(ff, "_fetch_daily_ranking_from_10jqka", _boom)
    monkeypatch.setattr(ff, "insert_fund_flow_snapshot", _boom)

    result = ff.sync_fund_flow_snapshot(force=True)
    assert result["status"] == "skipped"
    assert result["count"] == 0
    assert "force" in result["message"] or "基准" in result["message"]
