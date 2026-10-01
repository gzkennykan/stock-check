# -*- coding: utf-8 -*-
"""空转熔断（no_data_limit）行为守卫。

背景：``data/sync.py::sync_daily`` 的 akshare 分支逐只遍历全市场（5000+ 只），
每只之间 ``time.sleep(0.15)``。2026-10-01（国庆长假）实测：跑到 271/5235 仍全是
``no_data``，按此速度要 20~40 分钟才肯罢休 —— 长假期间属于纯浪费。

修法：连续 ``no_data_limit`` 只无数据即判定「本交易日全市场无新行情」并提前退出；
任何一次拿到真数据都清零计数器，故正常交易日不受影响。

本文件用**注入的假取数函数 + 假 symbols**验证熔断行为，不联网、不碰生产库。
"""
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import data.sync as sync_mod  # noqa: E402


def _run(symbols, fetch_results, limit, book=True):
    """跑 sync_daily 的核心循环，注入假取数与假库函数。

    ``fetch_results``: dict[symbol -> DataFrame|None]；缺省视为 None（no_data）。
    ``book``: 是否让 insert_kline_batch 真被记账（默认 True，测熔断本身时可关）。
    """
    calls: list[str] = []

    def fake_fetch(sym, base):
        calls.append(sym)
        return fetch_results.get(sym)

    # 🔴 sync_daily 在**函数体内** `from .database import insert_kline, insert_kline_batch`，
    # 所以这两个名字不在 data.sync 模块属性上，必须 patch `data.database` 上的原名。
    with mock.patch.object(sync_mod, "_fetch_latest_from_akshare", fake_fetch), \
         mock.patch.object(sync_mod, "_get_latest_date_for_symbol", lambda s: "2020-01-01"), \
         mock.patch.object(sync_mod, "_list_tracked_symbols",
                           lambda only_target=True: symbols), \
         mock.patch("data.database.insert_kline_batch", lambda b: None), \
         mock.patch("data.database.insert_kline", lambda *a, **k: None):
        res = sync_mod.sync_daily(symbols=symbols, no_data_limit=limit)
    return res, calls


def _df(n=1):
    import pandas as pd
    return pd.DataFrame({"trade_date": ["2026-09-30"] * n, "close": [10.0] * n})


def test_aborts_after_consecutive_no_data():
    """连续 no_data 达阈值 → 提前退出，且**不再继续请求**后续股票。"""
    syms = [f"000{i:03d}" for i in range(10)]
    res, calls = _run(syms, {}, limit=3)          # 全部 no_data
    assert res.get("aborted_reason"), "达到阈值却没有提前退出"
    assert len(calls) == 3, f"应当只请求 3 只就熔断，实际请求了 {len(calls)} 只"
    assert "连续 3 只无数据" in res["aborted_reason"]


def test_real_data_resets_the_counter():
    """只要中间拿到一次真数据，计数器必须清零 —— 否则正常交易日会被误熔断。"""
    syms = [f"000{i:03d}" for i in range(10)]

    # 场景 A：第 1 只就有数据 → 清零；随后 000001/2/3 三只 no_data 到阈值才熔断
    #         ⇒ 总共请求 4 只（1 有数据 + 3 无数据）
    res_a, calls_a = _run(syms, {"000000": _df(1)}, limit=3)
    assert res_a.get("aborted_reason"), "清零后重新累计 3 只，应当熔断"
    assert len(calls_a) == 4, f"预期请求 4 只，实际 {len(calls_a)}：{calls_a}"
    assert res_a["updated"] == 1, "第 1 只的数据必须被计入 updated"

    # 场景 B（对照）：前 2 只 no_data 后第 3 只有数据 → 清零；
    #         再 3 只 no_data 熔断 ⇒ 请求 6 只，证明「不是按总数、而是按连续数」算
    syms6 = [f"100{i:03d}" for i in range(8)]
    res_b, calls_b = _run(syms6, {"100002": _df(1)}, limit=3)
    assert res_b.get("aborted_reason"), "清零后重新累计 3 只，应当熔断"
    assert len(calls_b) == 6, f"预期请求 6 只，实际 {len(calls_b)}：{calls_b}"
    assert calls_b == syms6[:6], f"请求序列不符：{calls_b}"


def test_limit_zero_disables_breaker():
    """no_data_limit<=0 → 关闭熔断，必须跑完全部股票（回填场景）。"""
    syms = [f"000{i:03d}" for i in range(7)]
    res, calls = _run(syms, {}, limit=0)
    assert not res.get("aborted_reason"), "limit=0 时不应熔断"
    assert len(calls) == 7, f"应当跑完全部 7 只，实际 {len(calls)}"


def test_all_symbols_have_data_never_aborts():
    """全市场都有数据（正常交易日）→ 永不熔断。"""
    syms = [f"000{i:03d}" for i in range(6)]
    res, calls = _run(syms, {s: _df(1) for s in syms}, limit=3)
    assert not res.get("aborted_reason"), "有数据时不应熔断"
    assert len(calls) == 6
    assert res["updated"] == 6


def test_default_limit_is_reasonably_high():
    """默认阈值必须显著大于「正常交易日开头的零星停牌股」量级（个位数），
    否则会把正常交易日误熔断。"""
    assert sync_mod._NO_DATA_ABORT_STREAK >= 20, \
        f"默认阈值 {sync_mod._NO_DATA_ABORT_STREAK} 太小，有误熔断风险"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
