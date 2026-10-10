"""akshare amount 列回归守卫（2026-10-10）。

背景
----
``data/sync.py::_fetch_latest_from_akshare`` 旧版把 akshare 返回的 DataFrame
**硬编码裁成 OHLCV 5 列**::

    df = df[["open", "high", "low", "close", "volume"]].sort_index()

而 akshare 1.18.64 的 ``ak.stock_zh_a_daily()`` 实际返回::

    ['date', 'open', 'high', 'low', 'close', 'volume',
     'amount', 'outstanding_share', 'turnover']

—— ``amount``（成交额/元）被整列丢掉；再经 ``data/database.py::insert_kline*``
的「df 无 amount 列 → 写 None」兜底，使所有 ``source='akshare'`` 行 amount 恒 NULL
（2026-10-10 实测污染 20,717 行）。修复：改用模块级契约
``data/sync.py::_KLINE_SOURCE_COLS``（含 amount）做列交集。

本文件全部打桩：不建 DuckDB 连接、不联网、不依赖真实行情。

🔴 证伪力映射（把实现改回旧版，对应断言必变红 —— 请勿删除这些用例）
--------------------------------------------------------------------
* 把 ``data/sync.py::_KLINE_SOURCE_COLS`` 改回 5 列（去掉 amount）
    → ``test_returns_amount_column_with_values`` 变红（返回 df 无 amount 列）；
      ``test_source_columns_exclude_share_turnover`` 变红（列集不含 amount）。
* 把 ``_fetch_latest_from_akshare`` 里那一行改回硬编码
  ``df = df[["open","high","low","close","volume"]].sort_index()``
    → 同上两条断言同时变红（返回 df 只剩 5 列、无 amount）。
* 保留 5 列但新增 amount 数值错误（如填 0 / 单位换算错）
    → ``test_returns_amount_column_with_values`` 的**逐值相等**断言变红。
* 删掉「缺 amount 时只告警一次」的逻辑
    → ``test_missing_amount_warns_once`` 变红（capsys 无告警或计数不为 1）。
"""
import sys
import types
from pathlib import Path

import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import data.sync as syncmod  # noqa: E402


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


def test_returns_amount_column_with_values(monkeypatch):
    """★ 主回归：返回 df 必须含 amount，且数值**逐个相等**（不能只断言列存在）。"""
    _fake_akshare(monkeypatch, pd.DataFrame(_9COL))

    got = syncmod._fetch_latest_from_akshare("600519", "2026-09-01")

    assert got is not None
    assert "amount" in got.columns, "修复后必须保留 amount 列（旧版硬编码 5 列会丢掉）"
    assert list(got["amount"]) == [1.756915e9, 2.5e9], \
        f"amount 数值必须逐个相等，实际 {list(got['amount'])}"


def test_source_columns_exclude_share_turnover(monkeypatch):
    """契约是 6 列：保留 amount，排除不在表结构内的 outstanding_share / turnover。"""
    _fake_akshare(monkeypatch, pd.DataFrame(_9COL))

    got = syncmod._fetch_latest_from_akshare("600519", "2026-09-01")

    assert set(got.columns) == {"open", "high", "low", "close", "volume", "amount"}, \
        f"上游列契约应为 6 列，实际 {sorted(got.columns)}"
    assert "outstanding_share" not in got.columns
    assert "turnover" not in got.columns


def test_missing_amount_warns_once(monkeypatch, capsys):
    """🔴 静默失效守卫：上游缺 amount 时函数不崩、只 5 列，且**只告警一次**。"""
    monkeypatch.setattr(syncmod, "_AMOUNT_MISSING_WARNED", False)  # 复位进程级去重标志
    df5 = {k: _9COL[k] for k in ("date", "open", "high", "low", "close", "volume")}
    _fake_akshare(monkeypatch, pd.DataFrame(df5))

    got1 = syncmod._fetch_latest_from_akshare("600000", "2026-09-01")
    got2 = syncmod._fetch_latest_from_akshare("600001", "2026-09-01")

    assert got1 is not None and got2 is not None, "上游缺 amount 不得导致函数崩溃返回 None"
    assert "amount" not in got1.columns, "缺 amount 时按契约应只剩 5 列"
    assert set(got1.columns) == {"open", "high", "low", "close", "volume"}

    out = capsys.readouterr().out
    warns = [ln for ln in out.splitlines() if "amount" in ln and "NULL" in ln]
    assert len(warns) == 1, f"缺 amount 必须只告警一次，实际 {len(warns)} 条: {out!r}"
