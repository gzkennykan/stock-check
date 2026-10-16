"""守卫：已验证策略 ``daily_pullback`` 已接入「策略模板 · 信号验证」注册表。

🔴 证伪力映射（把哪一处改坏，哪条断言必红）
------------------------------------------------
| 变异 | 结果 |
|---|---|
| 从 ``TEMPLATES`` 删掉 daily_pullback 条目（注册表回到 6 条） | ``test_registered_in_registry`` 红 |
| ``params_schema`` 增/删键，与 ``DEFAULT_PARAMS`` 漂移 | ``test_params_keys_match_default_params`` 红 |
| ``vol_window`` 的 default 写成 ``5.0``（float）→ UI 渲染 float 控件 | ``test_vol_window_default_is_int`` 红 |
| 其余 4 个小数参数的 default 写成 int（如 ``0``）→ UI 渲染整数控件 | ``test_decimal_params_default_are_float`` 红 |
| ``score_col`` 由 None 改成某列名（该规则无天然排序） | ``test_score_col_is_none`` 红 |
| ``slow`` 未标 True（UI 不再给慢模板提示） | ``test_slow_flag_is_true`` 红 |
| ``run_fn`` 丢弃 ``symbol`` / ``close`` 列，或不再按 symbol 升序 | ``test_run_fn_returns_symbol_close_sorted`` 红 |
| 回踩判定写反（选中「前日跌 2%」的票 / 漏掉回踩票） | ``test_run_fn_selects_pullback_only`` 红 |
| 表不存在时返回 None 而非空 DataFrame | ``test_missing_table_returns_empty_df`` 红 |

被测：``data/strategy_templates.py::_run_daily_pullback`` 与 ``TEMPLATES`` 注册项。
全部用**内存库 + 合成 K 线**（monkeypatch 取数入口），**绝不连生产库**。
"""
from __future__ import annotations

import sys
from pathlib import Path

import duckdb
import pandas as pd
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import data.strategy_templates as st
from data.strategy_templates import (
    TEMPLATES,
    _run_daily_pullback,
    get_template,
)
from strategies.daily_pullback import DEFAULT_PARAMS

_START = "2026-09-01"


def _bars(symbol: str, closes, volumes):
    """合成某票的 K 线行，trade_date 用连续工作日。"""
    dates = pd.bdate_range(_START, periods=len(closes))
    return [
        (symbol, d.date(), float(c), float(v))
        for d, c, v in zip(dates, closes, volumes)
    ]


def _end_date() -> str:
    """合成序列的最后一根 K 线日期（= 12 个工作日中的最后一天）。"""
    return pd.bdate_range(_START, periods=12)[-1].strftime("%Y-%m-%d")


class _NoCloseConn:
    """包装内存连接：``execute`` 透传，``close`` 变 no-op。

    ``_run_daily_pullback`` 在 finally 里会 ``conn.close()``；若真把内存连接关掉，
    夹具内部的断言 / 二次调用就会炸。此处只屏蔽 close（不影响被测逻辑）。
    """

    def __init__(self, con):
        self._con = con

    def execute(self, *args, **kwargs):
        return self._con.execute(*args, **kwargs)

    def close(self):
        pass


@pytest.fixture()
def mem_db(monkeypatch):
    """内存库：两只「前日涨 5% → 当日缩量跌 1%」的回踩票 + 一只前日跌 2% 的对照票。"""
    con = duckdb.connect(":memory:")
    con.execute(
        "CREATE TABLE daily_kline (symbol VARCHAR, trade_date DATE, "
        "close DOUBLE, volume DOUBLE)"
    )
    pullback = [10.0] * 10 + [10.5, 10.395]      # 倒数第 2 日 +5%，最后一日 -1%
    vols = [1e6] * 11 + [5e5]                    # 最后一根缩量（量比 0.5）
    rows = (
        _bars("600001", pullback, vols)
        + _bars("600002", pullback, vols)
        + _bars("600009", [10.0] * 10 + [9.8, 9.8], [1e6] * 12)  # 前日跌 2%
    )
    con.executemany("INSERT INTO daily_kline VALUES (?, ?, ?, ?)", rows)
    monkeypatch.setattr(st, "get_connection", lambda *a, **k: _NoCloseConn(con))
    yield con
    con.close()


# ─────────────────────────── 注册表契约 ───────────────────────────

def test_registered_in_registry():
    """daily_pullback 必须出现在注册表中，且 get_template 可取回。"""
    assert "daily_pullback" in [t["id"] for t in TEMPLATES]
    assert get_template("daily_pullback") is not None


def test_params_keys_match_default_params():
    """🔴 防参数漂移：schema 键集合 == DEFAULT_PARAMS 键集合。"""
    t = get_template("daily_pullback")
    assert t is not None
    keys = {p["key"] for p in t["params_schema"]}
    assert keys == set(DEFAULT_PARAMS.keys())
    assert len(t["params_schema"]) == len(DEFAULT_PARAMS)


def test_vol_window_default_is_int():
    """整数参数 vol_window 的 default 必须是 int（否则 UI 渲染成 float 控件）。"""
    sch = {p["key"]: p for p in get_template("daily_pullback")["params_schema"]}
    d = sch["vol_window"]["default"]
    assert isinstance(d, int) and not isinstance(d, bool), d


def test_decimal_params_default_are_float():
    """4 个小数参数的 default 必须是 float（UI 靠 default 类型分控件）。"""
    sch = {p["key"]: p for p in get_template("daily_pullback")["params_schema"]}
    for key in ("prev_min", "cur_lo", "cur_hi", "vol_max"):
        d = sch[key]["default"]
        assert isinstance(d, float), f"{key}.default 必须 float，实得 {type(d)}"


def test_score_col_is_none():
    """布尔过滤规则无天然排序 → score_col 必须为 None。"""
    assert get_template("daily_pullback")["score_col"] is None


def test_slow_flag_is_true():
    """全市场逐票时序计算较重 → slow 必须 True。"""
    assert get_template("daily_pullback")["slow"] is True


# ─────────────────────────── run_fn 契约 ───────────────────────────

def test_run_fn_returns_symbol_close_sorted(mem_db):
    """返回列恰为 [symbol, close]，只含回踩票，且按 symbol 升序。"""
    df = _run_daily_pullback(_end_date(), {})
    assert list(df.columns) == ["symbol", "close"]
    assert df["symbol"].tolist() == ["600001", "600002"]
    assert df["close"].tolist() == [10.395, 10.395]


def test_run_fn_selects_pullback_only(mem_db):
    """回踩票被选中；「前日跌 2%」的对照票不被选中。"""
    picked = set(_run_daily_pullback(_end_date(), {})["symbol"])
    assert "600001" in picked
    assert "600009" not in picked


def test_missing_table_returns_empty_df(monkeypatch):
    """daily_kline 表不存在 → 返回空 DataFrame（而非 None）。"""
    con = duckdb.connect(":memory:")            # 故意不建表
    monkeypatch.setattr(st, "get_connection", lambda *a, **k: _NoCloseConn(con))
    out = _run_daily_pullback("2026-10-16", {})
    assert isinstance(out, pd.DataFrame)
    assert out.empty
    con.close()
