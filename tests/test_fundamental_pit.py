"""任务 ①-2 回归护栏 —— 新浪财务摘要「单一报告期锚定」+ 披露日降级（**纯函数、不联网、不写库**）。

背景
----
``data/fundamental.py::_parse_sina_abstract`` 旧实现**逐指标各取自己最近的非 NaN 日期**，
会把不同季度混进同一行：实测 150 只里 5 只 / 3.6% 跨季度混用，000016 的 ``roe`` 本应缺失却
回退 9 个月（到 20250930），000013 甚至回退到 2000-12-31；且 ``report_period = max(date_cols)``
与各指标真实来源**不同源** ⇒ 报告期列在骗人。

现改为**锚定最新报告期列（anchor）**：指标只在 anchor 列取值，缺失即缺键、禁止回退；
``report_period`` 与各指标**同源**。

证伪力（承重断言 —— 把实现改回「逐指标回退」必变红）
----------------------------------------------------
* ``test_parse_sina_abstract_locks_single_report_period``：
  ROE 仅在较早列有值 → 回退版会写入 ``roe``，本用例断言 ``"roe" not in res`` ⇒ 红。
* ``test_parse_sina_abstract_never_mixes_periods``：
  取值编码来源期次，回退版会把较早列的值带进来 ⇒ 红。
* ``test_parse_sina_abstract_duplicate_indicator_first_occurrence_wins``：
  改回「后出现的分类覆盖前面的」⇒ 断言变红。
* ``test_resolve_announce_date_degrades_gracefully``：
  去掉 ``_resolve_announce_date`` 的兜底 ``except`` ⇒ 抛异常 ⇒ 用例红。

本文件只测纯函数，不触碰网络 / DuckDB，可在任意环境稳定重跑。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import data.fundamental as fund
from data.fundamental import _parse_sina_abstract, _resolve_announce_date


# ───────────────────────── 合成宽表工具 ─────────────────────────

def _wide(indicator_rows: list[list], date_cols: list[str]) -> pd.DataFrame:
    """构造新浪 ``stock_financial_abstract`` 形状的合成宽表。

    :param indicator_rows: 每行为 ``[选项, 指标, anchor 值, 次新值, ...]``（与 date_cols 对齐）。
    :param date_cols: 报告期列（``YYYYMMDD``，**第一列最新 = anchor**）。
    """
    return pd.DataFrame(indicator_rows, columns=["选项", "指标"] + list(date_cols))


# ───────────────────────── 1. 单一报告期锚定 ─────────────────────────

def test_parse_sina_abstract_locks_single_report_period():
    """指标只在 anchor 列取值：较早列有值也不算；report_period 与 anchor 同源。

    证伪力：把实现改回「逐指标各取自己最近的非 NaN 日期」→ ``roe`` 会取到较早列 8.8 ⇒ 红。
    """
    df = _wide(
        [
            ["常用指标", "净资产收益率(ROE)", None, 8.8],   # 只在较早列(20260331)有值
            ["常用指标", "毛利率", 12.5, 99.9],             # anchor(20260630)有值
        ],
        ["20260630", "20260331"],
    )
    res = _parse_sina_abstract(df, "000016")
    assert res is not None
    assert "roe" not in res, "较早报告期的 ROE 被错误回退写入"
    assert res["gross_margin"] == 12.5
    assert res["report_period"] == "2026-06-30"


def test_parse_sina_abstract_never_mixes_periods():
    """取值编码来源期次：anchor=1、次新=2、最旧=3 ⇒ 返回值必须**全部**来自 anchor(1)。

    证伪力：回退版会引入 2 / 3 ⇒ 断言变红。
    """
    mapped = ["净资产收益率(ROE)", "毛利率", "基本每股收益", "资产负债率"]
    rows = [["常用指标", name, 1, 2, 3] for name in mapped]
    df = _wide(rows, ["20260630", "20260331", "20251231"])
    res = _parse_sina_abstract(df, "000001")

    present = {k for k in ("roe", "gross_margin", "eps", "debt_ratio") if k in res}
    assert present == {"roe", "gross_margin", "eps", "debt_ratio"}
    numeric_vals = {v for v in res.values() if isinstance(v, (int, float))}
    assert numeric_vals == {1}, f"混入了非 anchor 期的值：{numeric_vals}"
    assert res["report_period"] == "2026-06-30"


def test_parse_sina_abstract_duplicate_indicator_first_occurrence_wins():
    """同名指标在多个「选项」下重复时，首次出现优先（不被后出现的分类覆盖）。

    证伪力：改回「后写覆盖前写」⇒ 取到 20.0 ⇒ 红。
    """
    df = _wide(
        [
            ["常用指标", "毛利率", 10.0],
            ["盈利能力", "毛利率", 20.0],
        ],
        ["20260630"],
    )
    res = _parse_sina_abstract(df, "000001")
    assert res["gross_margin"] == 10.0


# ───────────────────────── 2. 披露日：映射 + 降级 ─────────────────────────

def test_resolve_announce_date_maps_period_and_returns_date(monkeypatch):
    """报告期 → period key 映射正确（0630→{y}半年报），并把「实际披露」格式化为 YYYY-MM-DD。"""
    seen: dict[str, str] = {}

    def _fake_load(period_key: str):
        seen["period"] = period_key
        return pd.DataFrame({"股票代码": ["600000"], "实际披露": ["2026-08-28"]})

    monkeypatch.setattr(fund, "_load_disclosure", _fake_load)
    assert _resolve_announce_date("600000", "2026-06-30") == "2026-08-28"
    assert seen["period"] == "2026半年报"


def test_resolve_announce_date_degrades_gracefully(monkeypatch):
    """akshare 抛异常时返回 None 且**不抛**（best-effort，绝不打断取数）。

    证伪力：去掉 ``_resolve_announce_date`` / ``_load_disclosure`` 的兜底 except ⇒ 抛 ⇒ 红。
    """
    import akshare as ak

    def _boom(*_args, **_kwargs):
        raise RuntimeError("network down")

    # 清空披露表缓存，确保走到真实取数路径（否则可能命中已缓存的结果）。
    monkeypatch.setattr(fund, "_DISCLOSURE_CACHE", {})
    monkeypatch.setattr(ak, "stock_report_disclosure", _boom)

    assert _resolve_announce_date("600000", "2026-06-30") is None
