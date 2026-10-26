# -*- coding: utf-8 -*-
"""A3 守卫：上游 .day 新鲜度判定。

为什么需要这些用例
------------------
2026-10-23 的事故形态是「链跑完了、链尾 exit 0、但当日只入库 1,058 行」。
守卫的**全部价值**在于把这种静默失败变成红灯，所以用例要盯三件事：

* 取**最小**末根日期（任一指数落后即视为没下完）——用最大值会漏判；
* 判不了交易日时**必须失败**，不能降级成"放行"（放行＝可能写半天的数据）；
* 非交易日/未收盘必须**放行**，否则每个节假日都把整条链拦死。

🔴 证伪力：judge 改 `min` 为 `max` → 用例 5 红；
          `trading is None` 分支改成返回 EXIT_OK → 用例 4 红；
          skip_reason 去掉收盘时间判断 → 用例 8 红。
"""
from __future__ import annotations

import json
import sys
from datetime import date, datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import tools.check_tdx_freshness as ctf  # noqa: E402

EXP = date(2026, 10, 26)          # 周一
BARS_OK = {"sh000001.day": EXP, "sz399001.day": EXP, "sz399006.day": EXP}
BARS_STALE = {"sh000001.day": date(2026, 10, 23),
              "sz399001.day": date(2026, 10, 23),
              "sz399006.day": date(2026, 10, 23)}


def test_judge_fresh_passes():
    assert ctf.judge(EXP, BARS_OK, trading=True) == (ctf.EXIT_OK, "fresh")


def test_judge_stale_on_trading_day_fails():
    rc, why = ctf.judge(EXP, BARS_STALE, trading=True)
    assert rc == ctf.EXIT_STALE, f"交易日陈旧必须拦下，实际 rc={rc} ({why})"


def test_judge_stale_on_holiday_passes():
    """休市日本就不该有新 bar —— 必须放行，否则节假日整条链被拦死。"""
    assert ctf.judge(EXP, BARS_STALE, trading=False)[0] == ctf.EXIT_OK


def test_judge_stale_with_unknown_calendar_fails():
    """判不了交易日时宁可红灯：放行可能写进半天数据（10-23 的失败模式）。"""
    rc, why = ctf.judge(EXP, BARS_STALE, trading=None)
    assert rc == ctf.EXIT_STALE, f"日历未知 + 陈旧 必须失败，实际 rc={rc} ({why})"


def test_judge_uses_minimum_not_maximum():
    """一只指数已更新、另两只没更新 → 整包未下完，仍要判陈旧。"""
    mixed = {"sh000001.day": EXP,                       # 已更新
             "sz399001.day": date(2026, 10, 23),        # 落后
             "sz399006.day": date(2026, 10, 23)}
    rc, _ = ctf.judge(EXP, mixed, trading=True)
    assert rc == ctf.EXIT_STALE, "用了最大值 → 会漏判半包下载"


def test_judge_all_unreadable_is_fatal():
    rc, _ = ctf.judge(EXP, {"sh000001.day": None, "sz399001.day": None,
                            "sz399006.day": None}, trading=True)
    assert rc == ctf.EXIT_FATAL, "三只指数都读不出来属配置问题，应为致命而不是陈旧"


def test_skip_reason_weekend():
    assert ctf.skip_reason(datetime(2026, 10, 24, 18, 0), date(2026, 10, 24)) == "周末"


def test_skip_reason_before_close():
    r = ctf.skip_reason(datetime(2026, 10, 26, 14, 59), EXP)
    assert r is not None and "未收盘" in r, f"盘中不应判陈旧，实际 {r}"


def test_skip_reason_after_close_checks():
    assert ctf.skip_reason(datetime(2026, 10, 26, 15, 0), EXP) is None
    assert ctf.skip_reason(datetime(2026, 10, 26, 18, 0), EXP) is None


def test_skip_reason_explicit_other_date_always_checks():
    """显式 --date 补跑别的交易日时，不受"未收盘"限制。"""
    assert ctf.skip_reason(datetime(2026, 10, 26, 10, 0), date(2026, 10, 22)) is None


def test_is_trading_day_weekend_without_network():
    """周末判定不联网（日历接口挂了也不影响）。"""
    assert ctf.is_trading_day(date(2026, 10, 24)) is False


def test_last_bar_date_missing_file(tmp_path):
    assert ctf.last_bar_date(tmp_path / "nope.day") is None


def test_calendar_cache_roundtrip(tmp_path, monkeypatch):
    cache = tmp_path / "cal.json"
    monkeypatch.setattr(ctf, "CALENDAR_CACHE", cache)
    cache.write_text(json.dumps({"fetched": EXP.isoformat(),
                                 "dates": ["2026-10-23", "2026-10-26"]}),
                     encoding="utf-8")
    days = ctf._load_calendar_cache(EXP)
    assert days == {date(2026, 10, 23), date(2026, 10, 26)}


def test_calendar_cache_rejects_when_not_covering_today(tmp_path, monkeypatch):
    """缓存只到今天之前 → 无效（否则"今天不在集合里"会被误判成非交易日）。"""
    cache = tmp_path / "cal.json"
    monkeypatch.setattr(ctf, "CALENDAR_CACHE", cache)
    cache.write_text(json.dumps({"fetched": "2026-10-20",
                                 "dates": ["2026-10-19", "2026-10-20"]}),
                     encoding="utf-8")
    assert ctf._load_calendar_cache(EXP) is None


def test_calendar_cache_rejects_when_too_old(tmp_path, monkeypatch):
    cache = tmp_path / "cal.json"
    monkeypatch.setattr(ctf, "CALENDAR_CACHE", cache)
    cache.write_text(json.dumps({"fetched": "2026-08-01",
                                 "dates": ["2026-10-26"]}), encoding="utf-8")
    assert ctf._load_calendar_cache(EXP) is None


def test_run_skips_before_close_via_clock(tmp_path):
    """盘中手动跑：直接跳过，不读 .day、不联网。"""
    rc = ctf.run(vipdoc=tmp_path, wait_seconds=0,
                 now=datetime(2026, 10, 26, 11, 0))
    assert rc == ctf.EXIT_OK


def test_run_fatal_when_vipdoc_missing(tmp_path):
    assert ctf.run(vipdoc=tmp_path / "no_such_dir", wait_seconds=0,
                   now=datetime(2026, 10, 26, 18, 0)) == ctf.EXIT_FATAL


def test_run_holiday_skips_without_waiting(tmp_path, monkeypatch):
    """休市日不能白等 600s —— 必须由日历直接短路。"""
    monkeypatch.setattr(ctf, "is_trading_day", lambda d, use_calendar=True: False)
    called = {"n": 0}

    def _boom(*a, **k):
        called["n"] += 1
        raise AssertionError("休市日不应再读 .day")

    monkeypatch.setattr(ctf, "read_index_bars", _boom)
    rc = ctf.run(vipdoc=tmp_path, wait_seconds=600,
                 now=datetime(2026, 10, 26, 18, 0))
    assert rc == ctf.EXIT_OK and called["n"] == 0
