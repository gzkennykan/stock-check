"""M11-B 回归护栏 —— 盈利能力取数「DB / API 双分支输出列契约一致」防回退。

背景
----
``data/screener.py::_fetch_profitability_data`` 是「DB 优先、API 补充」双分支：

* **DB 分支**（``get_profitability_db()``，等价 ``SELECT * FROM stock_profitability``）
  返回**物理列名**：``symbol / name / net_profit_growth / ...``，且**没有** ``code``。
* **API 分支**（``_map_yjbb_columns``）返回**业务列名**，输出契约恒为
  ``_YJBB_OUTPUT_COLUMNS = ["code", "roe", "profit_growth", "gross_margin", "announce_date"]``。

两条分支列名不一致 ⇒ 调用方按业务列名取值时 KeyError。实测后果：
``get_combined_data``（``data/screener.py:490``）的 ``merged.merge(profit, on="code")``
在 ``profit`` 来自 DB 分支时抛 ``KeyError: 'code'``（智能选股页链路）。该缺陷长期被
掩盖，因为 ``stock_profitability`` 表当前为空，DB 分支从没被走到。

现于 DB 分支返回前经纯函数 ``_normalize_profit_db_rows`` **严格**归一到 API 分支那条
既有契约（rename ``symbol→code`` / ``net_profit_growth→profit_growth`` + ``code`` 补零 +
数值 coerce），使「无论数据来自 DB 还是 API，输出列集合与顺序逐字相同」。

证伪力（承重断言 —— 把 DB 分支回退成 ``return cached`` 会变红的用例）
--------------------------------------------------------------------
* ``test_db_branch_returns_api_contract``：DB 分支直接透传物理列名 → 列契约断言红。
* ``test_e2e_merge_on_code_from_db_does_not_raise``：原崩溃路径（``merge(on="code")``）
  → 回退时抛 ``KeyError: 'code'`` → 红。

本文件全程**不联网、不连生产库**：DB / akshare 两个上游均用 monkeypatch 桩替换，
且 e2e 的 akshare 用内存假模块，不触发真实 akshare 导入。
"""
from __future__ import annotations

import sys
import types

import pandas as pd

import data.screener as screener
from data.screener import (
    _YJBB_OUTPUT_COLUMNS,
    _fetch_profitability_data,
    _normalize_profit_db_rows,
)

# ── 合成「DB 物理列名」frame（含多余物理列，用于证投影裁剪） ──
_DB_FRAME = pd.DataFrame({
    "symbol": ["1", "600519"],
    "name": ["甲公司", "乙公司"],
    "roe": [9.87, 8.76],
    "net_profit_growth": [12.34, 23.45],
    "gross_margin": [45.67, 54.32],
    "net_margin": [1.0, 2.0],
    "revenue_growth": [3.0, 4.0],
    "eps": [0.5, 0.6],
    "bps": [5.5, 6.6],
    "report_date": ["2026-06-30", "2026-06-30"],
    "announce_date": ["2026-08-30", "2026-08-31"],
    "updated_at": ["2026-07-01 00:00:00", "2026-07-01 00:00:00"],
})

# ── 合成「akshare stock_yjbb_em 原始」frame（含 _map_yjbb_columns 全部 5 个源列） ──
_RAW_API = pd.DataFrame([
    {"股票代码": "1", "净资产收益率": 9.87, "净利润-同比增长": 12.34,
     "销售毛利率": 45.67, "最新公告日期": "2026-08-30"},
    {"股票代码": "600519", "净资产收益率": 8.76, "净利润-同比增长": 23.45,
     "销售毛利率": 54.32, "最新公告日期": "2026-08-31"},
])

_EXPECTED_CODE = ["000001", "600519"]
# 输出契约：显式列出 5 列（含 announce_date），不用 >= 消音。
_EXPECTED_COLUMNS = ["code", "roe", "profit_growth", "gross_margin", "announce_date"]


def _install_fake_akshare(monkeypatch, raw: pd.DataFrame) -> None:
    """注入内存假 ``akshare`` 模块（避免真实导入 / 网络），只提供 ``stock_yjbb_em``。"""
    fake = types.ModuleType("akshare")
    fake.stock_yjbb_em = lambda *a, **k: raw
    monkeypatch.setitem(sys.modules, "akshare", fake)


def _stub_db(monkeypatch, frame: pd.DataFrame) -> None:
    """桩掉 DB 分支上游：判新鲜为真、返回给定 frame。"""
    monkeypatch.setattr("data.database.is_profitability_fresh", lambda *a, **k: True)
    monkeypatch.setattr("data.database.get_profitability_db", lambda *a, **k: frame)


def _stub_api(monkeypatch, tmp_path, raw: pd.DataFrame) -> None:
    """桩掉 API 分支上游：判新鲜为假 + 假 akshare + 不写生产库 / 不写仓库缓存。"""
    monkeypatch.setattr("data.database.is_profitability_fresh", lambda *a, **k: False)
    monkeypatch.setattr("data.database.insert_stock_profitability", lambda *a, **k: None)
    monkeypatch.setattr(screener, "_PROFIT_CACHE_FILE", tmp_path / "profit_cache.csv")
    _install_fake_akshare(monkeypatch, raw)


# ───────────────────────── 纯函数：投影 / 补零 / coerce ─────────────────────────

def test_normalize_projects_coerces_and_zfills():
    """DB 物理列 → 业务契约：严格五列、裁多余列、``code`` 补零、数值 coerce+fillna(0)。"""
    df = pd.DataFrame({
        "symbol": ["1", "600519"],
        "net_profit_growth": ["12.34", None],
        "roe": ["不适用", 8.76],
        "gross_margin": [45.67, 54.32],
        "name": ["甲", "乙"],             # 多余物理列 → 必须被裁掉
    })
    out = _normalize_profit_db_rows(df)

    assert list(out.columns) == _EXPECTED_COLUMNS
    assert "symbol" not in out.columns
    assert "net_profit_growth" not in out.columns
    assert "name" not in out.columns
    assert out["code"].tolist() == _EXPECTED_CODE        # "1" → "000001"
    assert out["roe"].tolist() == [0.0, 8.76]            # 不可解析 → 0
    assert out["profit_growth"].tolist() == [12.34, 0.0]  # None → 0
    assert out["gross_margin"].tolist() == [45.67, 54.32]
    # DB 未提供 announce_date 物理列 → 补 None 占位（**绝不** 填 0）。
    assert out["announce_date"].tolist() == [None, None]


def test_normalize_passes_through_db_announce_date():
    """DB 物理列 ``announce_date`` 直接透传（不转换、不填 0、不被裁掉）。"""
    df = pd.DataFrame({
        "symbol": ["1", "600519"],
        "roe": [9.87, 8.76],
        "net_profit_growth": [12.34, 23.45],
        "gross_margin": [45.67, 54.32],
        "announce_date": ["2026-08-30", None],
    })
    out = _normalize_profit_db_rows(df)
    assert out["announce_date"].tolist() == ["2026-08-30", None]


def test_normalize_empty_frame_returns_asis():
    """空 frame 原样返回（与 ``_normalize_lhb_db_rows`` 同形），不抛异常。"""
    out = _normalize_profit_db_rows(pd.DataFrame())
    assert out.empty


# ───────────────────────── 双路契约（DB / API） ─────────────────────────

def test_db_branch_returns_api_contract(monkeypatch):
    """(a)(b)(c) DB 分支：列集合/顺序 == 五列契约；code 补零；无物理列；announce_date 透传。"""
    _stub_db(monkeypatch, _DB_FRAME)

    out = _fetch_profitability_data()

    assert list(out.columns) == _EXPECTED_COLUMNS
    assert list(out.columns) == _YJBB_OUTPUT_COLUMNS
    assert out["code"].tolist() == _EXPECTED_CODE
    assert "symbol" not in out.columns
    assert "net_profit_growth" not in out.columns
    assert out["roe"].tolist() == [9.87, 8.76]
    assert out["profit_growth"].tolist() == [12.34, 23.45]
    assert out["gross_margin"].tolist() == [45.67, 54.32]
    assert out["announce_date"].tolist() == ["2026-08-30", "2026-08-31"]


def test_empty_db_falls_through_to_api_contract(monkeypatch, tmp_path):
    """DB 判新鲜但**空表** → 落到 API 分支，输出仍为同一契约。"""
    _stub_db(monkeypatch, pd.DataFrame())
    _stub_api(monkeypatch, tmp_path, _RAW_API)

    out = _fetch_profitability_data()

    assert list(out.columns) == _EXPECTED_COLUMNS
    assert out["code"].tolist() == _EXPECTED_CODE
    assert out["announce_date"].tolist() == ["2026-08-30", "2026-08-31"]


def test_api_branch_returns_api_contract(monkeypatch, tmp_path):
    """API 分支（不新鲜）输出契约与 DB 分支逐字相同。"""
    _stub_api(monkeypatch, tmp_path, _RAW_API)

    out = _fetch_profitability_data()

    assert list(out.columns) == _EXPECTED_COLUMNS
    assert out["code"].tolist() == _EXPECTED_CODE
    assert out["roe"].tolist() == [9.87, 8.76]
    assert out["profit_growth"].tolist() == [12.34, 23.45]
    assert out["gross_margin"].tolist() == [45.67, 54.32]
    assert out["announce_date"].tolist() == ["2026-08-30", "2026-08-31"]


def test_db_and_api_branches_columns_identical(monkeypatch, tmp_path):
    """②承重：同一份「逻辑数据」分别走 DB / API 两分支 → 输出**逐字相同**（列集合+顺序）。"""
    _stub_db(monkeypatch, _DB_FRAME)
    db_out = _fetch_profitability_data()

    _stub_api(monkeypatch, tmp_path, _RAW_API)
    api_out = _fetch_profitability_data()

    assert list(db_out.columns) == list(api_out.columns) == _EXPECTED_COLUMNS
    # 且两分支逐行取值一致（code / 三个数值列 / announce_date）。
    for col in _EXPECTED_COLUMNS:
        assert db_out[col].tolist() == api_out[col].tolist(), f"列 {col} 两分支不一致"


# ───────────────────────── 端到端：复现原崩溃路径 ─────────────────────────

def test_e2e_merge_on_code_from_db_does_not_raise(monkeypatch):
    """(d) 端到端：DB 分支结果喂给 ``merge(on="code")`` **不抛异常**，三列齐全。

    把 DB 分支回退成 ``return cached`` 时，此处复现 ``KeyError: 'code'``。
    """
    _stub_db(monkeypatch, _DB_FRAME)
    profit = _fetch_profitability_data()

    base = pd.DataFrame({"code": ["000001"], "price": [1.0]})
    merged = base.merge(profit, on="code", how="left")   # 原崩溃路径

    assert len(merged) == 1
    for col in ("roe", "profit_growth", "gross_margin"):
        assert col in merged.columns
    assert merged.loc[0, "roe"] == 9.87
