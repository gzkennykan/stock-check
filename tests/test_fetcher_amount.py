"""``data/fetcher.py::_fetch_akshare_sina`` 的 amount 列回归守卫（2026-10-10 第二轮）。

背景
----
第一轮修了 ``data/sync.py`` 的同类缺陷（把这些 df 硬编码裁成 OHLCV 5 列，丢掉
akshare ``stock_zh_a_daily`` 返回的 ``amount``/成交额元）。``data/fetcher.py`` 的
``_fetch_akshare_sina`` 是**同型**缺陷：其产物经 ``fetch_data()`` 双写
（``save_to_csv`` + ``insert_kline``）与 ``load_from_csv`` → ``insert_kline`` 回写，
同样使 ``source='akshare'`` 行 amount 恒 NULL。修法与 sync.py 一致：复用
``data/sync.py::_KLINE_SOURCE_COLS`` 按契约取交集保留 amount。

本文件全部打桩：不联网、不建真实 DB、不碰生产库。

🔴 证伪力映射（把实现改回旧版，对应断言必变红 —— 请勿删除这些用例）
--------------------------------------------------------------------
* 把 ``data/fetcher.py`` 那一行改回
  ``df = df[["open", "high", "low", "close", "volume"]]``
    → ``test_akshare_has_amount_with_values`` 变红（返回 df 无 amount）；
      ``test_akshare_columns_exclude_share_turnover`` 变红（列集不含 amount）。
* 反过来给 ``_fetch_yfinance`` 臆造一个 amount 列
    → ``test_yfinance_still_five_columns`` 变红。
"""
import sys
import types
from pathlib import Path

import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import data.fetcher as fetcher  # noqa: E402


def _fake_akshare(monkeypatch, df: pd.DataFrame) -> None:
    """把 ``akshare.stock_zh_a_daily`` 换成返回固定 df 的桩（不导入真 akshare）。"""
    fake = types.ModuleType("akshare")
    fake.stock_zh_a_daily = lambda symbol, start_date, end_date, adjust: df
    monkeypatch.setitem(sys.modules, "akshare", fake)


# akshare 1.18.64 实测的 9 列形状（含 amount / outstanding_share / turnover）。
_9COL = {
    "date": ["2026-09-15", "2026-09-16"],
    "open": [1.0, 2.0],
    "high": [1.0, 2.0],
    "low": [1.0, 2.0],
    "close": [1.0, 2.0],
    "volume": [100, 200],
    "amount": [1.756915e9, 2.5e9],       # 成交额（元）
    "outstanding_share": [1.0, 2.0],     # 不在契约内
    "turnover": [0.1, 0.2],              # 不在契约内
}


def test_akshare_has_amount_with_values(monkeypatch):
    """★ 主回归：返回 df 必须含 amount，且数值**逐个相等**（不能只断言列存在）。"""
    _fake_akshare(monkeypatch, pd.DataFrame(_9COL))

    got = fetcher._fetch_akshare_sina("600519", "20260901", "20260930")

    assert "amount" in got.columns, "修复后必须保留 amount 列（旧版硬编码 5 列会丢掉）"
    assert list(got["amount"]) == [1.756915e9, 2.5e9], \
        f"amount 数值必须逐个相等，实际 {list(got['amount'])}"


def test_akshare_columns_exclude_share_turnover(monkeypatch):
    """契约是 6 列：保留 amount，排除不在表结构内的 outstanding_share / turnover。"""
    _fake_akshare(monkeypatch, pd.DataFrame(_9COL))

    got = fetcher._fetch_akshare_sina("600519", "20260901", "20260930")

    assert set(got.columns) == {"open", "high", "low", "close", "volume", "amount"}, \
        f"上游列契约应为 6 列，实际 {sorted(got.columns)}"
    assert "outstanding_share" not in got.columns
    assert "turnover" not in got.columns


def test_yfinance_still_five_columns(monkeypatch):
    """``_fetch_yfinance`` **不得**改动：yfinance 本就没有成交额，保持 5 列。"""
    fake = types.ModuleType("yfinance")

    class _Ticker:
        def __init__(self, symbol):
            self.symbol = symbol

        def history(self, start, end):
            return pd.DataFrame({"Open": [1.0], "High": [1.0], "Low": [1.0],
                                 "Close": [1.0], "Volume": [100]})

    fake.Ticker = _Ticker
    monkeypatch.setitem(sys.modules, "yfinance", fake)

    got = fetcher._fetch_yfinance("AAPL", "2026-09-01", "2026-09-30")

    assert set(got.columns) == {"open", "high", "low", "close", "volume"}, \
        f"yfinance 应保持 5 列，实际 {sorted(got.columns)}"
