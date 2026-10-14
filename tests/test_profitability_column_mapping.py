"""M11-B 回归护栏 —— 盈利能力取数「按列名取列」防回退（**纯函数、不联网、不写库**）。

背景
----
``data/screener.py::_fetch_profitability_data`` 旧实现解析 ``ak.stock_yjbb_em``
返回值时用**位置索引**取列（``cols[1]`` / ``cols[8]`` / ``cols[11]`` / ``cols[13]``）。
一旦 akshare 增删/重排该接口列布局（本项目历史上已发生过一次 akshare **接口名**
漂移，列布局漂移是同级风险），位置索引会**静默取错列**，错值再被
``pd.to_numeric(errors="coerce")`` 吞成 NaN、``fillna(0)`` 变成 **0** ——
不抛异常、不报警，选股结果直接错（与历史「7 张表恒 0 行」的位置耦合属同一族缺陷）。

现改为经纯函数 ``_map_yjbb_columns`` **按列名**映射；任一必需源列缺失时"响亮失败"
（``logger.warning`` 点名列名 + 返回空表），**绝不**静默填 0。

证伪力（承重断言 —— 把 ``_map_yjbb_columns`` 回退成位置映射会变红的用例）
--------------------------------------------------------------------
* ``test_column_order_shuffled_still_correct``：列顺序整体反转后，位置映射必取错列 → 红。
* ``test_extra_column_inserted_still_correct``：中间插入一列后位置错位 → 红。
* ``test_missing_required_column_fails_loud``：位置映射不检查列名，不会返回空表 → 红。

本文件只测纯函数，不触碰网络 / DuckDB，可在任意环境稳定重跑。
"""
from __future__ import annotations

import logging

import pandas as pd
import pytest

from data.screener import (
    _YJBB_FIELD_MAP,
    _YJBB_OPTIONAL_MAP,
    _YJBB_REQUIRED_MAP,
    _map_yjbb_columns,
)

# 实测到的 akshare(``stock_yjbb_em(date="20260630")``, 11449 行 × 16 列) **真实列顺序**。
_REAL_COLUMNS: list[str] = [
    "序号",
    "股票代码",
    "股票简称",
    "每股收益",
    "营业总收入-营业总收入",
    "营业总收入-同比增长",
    "营业总收入-季度环比增长",
    "净利润-净利润",
    "净利润-同比增长",
    "净利润-季度环比增长",
    "每股净资产",
    "净资产收益率",
    "每股经营现金流量",
    "销售毛利率",
    "所处行业",
    "最新公告日期",
]

# 两行合成样例：各列数值互不相同，便于判别"是否取错列"。
_ROWS: list[dict[str, object]] = [
    {
        "序号": 1, "股票代码": "1", "股票简称": "甲公司", "每股收益": 1.11,
        "营业总收入-营业总收入": 100.0, "营业总收入-同比增长": 11.1,
        "营业总收入-季度环比增长": 1.1, "净利润-净利润": 10.0,
        "净利润-同比增长": 12.34, "净利润-季度环比增长": 1.2,
        "每股净资产": 5.5, "净资产收益率": 9.87, "每股经营现金流量": 1.5,
        "销售毛利率": 45.67, "所处行业": "银行", "最新公告日期": "2026-08-30",
    },
    {
        "序号": 2, "股票代码": "600519", "股票简称": "乙公司", "每股收益": 2.22,
        "营业总收入-营业总收入": 200.0, "营业总收入-同比增长": 22.2,
        "营业总收入-季度环比增长": 2.2, "净利润-净利润": 20.0,
        "净利润-同比增长": 23.45, "净利润-季度环比增长": 2.3,
        "每股净资产": 6.6, "净资产收益率": 8.76, "每股经营现金流量": 2.5,
        "销售毛利率": 54.32, "所处行业": "白酒", "最新公告日期": "2026-08-31",
    },
]

_EXPECTED_CODE = ["000001", "600519"]          # "1" → 零填充 6 位
_EXPECTED_ROE = [9.87, 8.76]
_EXPECTED_PROFIT_GROWTH = [12.34, 23.45]
_EXPECTED_GROSS_MARGIN = [45.67, 54.32]
_EXPECTED_ANNOUNCE_DATE = ["2026-08-30", "2026-08-31"]

# 输出契约：显式列出 5 列（含 announce_date），不用 >= 消音。
_EXPECTED_COLUMNS = ["code", "roe", "profit_growth", "gross_margin", "announce_date"]


def _build_raw(column_order: list[str]) -> pd.DataFrame:
    """按给定列顺序，用样例行构造合成原始表（模拟 akshare 返回值）。"""
    return pd.DataFrame(
        {c: [r[c] for r in _ROWS] for c in column_order},
        columns=list(column_order),
    )


def _assert_mapped(df: pd.DataFrame) -> None:
    """断言映射结果符合输出契约：列集合/顺序 + 五列取值。"""
    assert list(df.columns) == _EXPECTED_COLUMNS
    assert len(df) == 2
    assert df["code"].tolist() == _EXPECTED_CODE
    assert df["roe"].tolist() == _EXPECTED_ROE
    assert df["profit_growth"].tolist() == _EXPECTED_PROFIT_GROWTH
    assert df["gross_margin"].tolist() == _EXPECTED_GROSS_MARGIN
    assert df["announce_date"].tolist() == _EXPECTED_ANNOUNCE_DATE


# ───────────────────────── (a) 真实列顺序 ─────────────────────────

def test_real_column_order_correct():
    """(a) 用实测到的真实列顺序构造合成表 → 四个字段值正确。"""
    raw = _build_raw(_REAL_COLUMNS)
    _assert_mapped(_map_yjbb_columns(raw))


# ───────────────────────── (b) 列顺序打乱（承重） ─────────────────────────

def test_column_order_shuffled_still_correct():
    """(b) 承重：同一组列名、顺序整体反转 → 结果仍正确（位置映射在此必红）。"""
    raw = _build_raw(list(reversed(_REAL_COLUMNS)))
    assert raw.columns.tolist() == list(reversed(_REAL_COLUMNS))
    _assert_mapped(_map_yjbb_columns(raw))


# ───────────────────────── (c) 中间插列（承重） ─────────────────────────

def test_extra_column_inserted_still_correct():
    """(c) 承重：中间插入一个新列（模拟 akshare 增列）→ 结果仍正确。"""
    inserted_col = "新指标-未来新增"
    raw = _build_raw(_REAL_COLUMNS)
    raw.insert(3, inserted_col, [0.0, 0.0])
    assert raw.columns.tolist() == _REAL_COLUMNS[:3] + [inserted_col] + _REAL_COLUMNS[3:]
    _assert_mapped(_map_yjbb_columns(raw))


# ───────────────────────── (d) 缺必需列 → 响亮失败（承重） ─────────────────────────

@pytest.mark.parametrize("missing_col", list(_YJBB_REQUIRED_MAP))
def test_missing_required_column_fails_loud(caplog, missing_col: str):
    """(d) 承重：删掉任一**必需**列 → 返回空表 + 点名列名的 warning，绝不静默给出 0。

    注意：参数化范围是 ``_YJBB_REQUIRED_MAP``（**不含**可选列 ``最新公告日期``）——
    可选列缺失按设计**不**走响亮失败（见 ``test_missing_optional_column_does_not_abandon``）。
    """
    raw = _build_raw([c for c in _REAL_COLUMNS if c != missing_col])
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="data.screener"):
        out = _map_yjbb_columns(raw)

    # 1) 输出契约：列集合/顺序仍是五列，但**零行**。
    assert out.empty
    assert list(out.columns) == _EXPECTED_COLUMNS
    assert out.shape[0] == 0

    # 2) 显式断言「不会静默给出 0」：既无数据行，也不存在被填成 0 的 roe 行。
    assert len(out) == 0
    assert not (out["roe"] == 0).any()

    # 3) 响亮：warning 逐一点名缺失列，并附带实际列名清单。
    msgs = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any(missing_col in m for m in msgs), f"未点名缺失列 {missing_col}: {msgs}"
    assert any("股票代码" in m for m in msgs), f"warning 未附实际列名清单: {msgs}"


# ───────────────────────── 契约加固 ─────────────────────────

def test_field_map_matches_real_column_names():
    """映射表的**源列名**必须与实测真实列名一致（防止映射表本身漂移到错名字）。"""
    assert set(_YJBB_FIELD_MAP) <= set(_REAL_COLUMNS)
    # 完整映射表＝必需 ∪ 可选，业务列名显式列出这 5 个。
    assert set(_YJBB_FIELD_MAP.values()) == {
        "code", "roe", "profit_growth", "gross_margin", "announce_date",
    }
    assert set(_YJBB_REQUIRED_MAP.values()) == {
        "code", "roe", "profit_growth", "gross_margin",
    }
    assert set(_YJBB_OPTIONAL_MAP.values()) == {"announce_date"}
    assert _YJBB_OPTIONAL_MAP["最新公告日期"] == "announce_date"


def test_announce_date_mapped_as_yyyy_mm_dd():
    """①16 列映射出的 announce_date 为 YYYY-MM-DD 字符串（不是 datetime / 数字）。"""
    out = _map_yjbb_columns(_build_raw(_REAL_COLUMNS))
    assert out["announce_date"].tolist() == ["2026-08-30", "2026-08-31"]
    assert all(isinstance(v, str) for v in out["announce_date"].tolist())


def test_announce_date_unparseable_becomes_none_not_zero():
    """announce_date 不可解析 → None（**绝不** 被 fillna(0) 成数字 0）。"""
    raw = _build_raw(_REAL_COLUMNS)
    raw["最新公告日期"] = ["不适用", None]
    out = _map_yjbb_columns(raw)
    assert out["announce_date"].tolist() == [None, None]
    assert not (out["announce_date"] == 0).any()


def test_missing_optional_column_does_not_abandon():
    """③承重：原始表**缺** ``最新公告日期`` → 整批**不**放弃；该列值为 None，余列照常。"""
    raw = _build_raw([c for c in _REAL_COLUMNS if c != "最新公告日期"])
    out = _map_yjbb_columns(raw)

    assert list(out.columns) == _EXPECTED_COLUMNS
    assert len(out) == 2                                  # 未被放弃
    assert out["code"].tolist() == _EXPECTED_CODE
    assert out["roe"].tolist() == _EXPECTED_ROE
    assert out["profit_growth"].tolist() == _EXPECTED_PROFIT_GROWTH
    assert out["gross_margin"].tolist() == _EXPECTED_GROSS_MARGIN
    assert out["announce_date"].tolist() == [None, None]  # 可选列缺失 → None


def test_numeric_coercion_does_not_hide_missing_column():
    """守卫自证：列齐全时非法数值应被 coerce 成 0，但**列缺失**绝不由 coerce 兜底。"""
    raw = _build_raw(_REAL_COLUMNS)
    raw["净资产收益率"] = ["不适用", 8.76]          # 整列替换为 object，含不可解析值
    out = _map_yjbb_columns(raw)
    assert out["roe"].tolist() == [0.0, 8.76]

    # 缺列则走响亮失败：返回空表，绝不返回"被 coerce/fillna 成 0"的行。
    raw_missing = _build_raw([c for c in _REAL_COLUMNS if c != "净资产收益率"])
    out_missing = _map_yjbb_columns(raw_missing)
    assert out_missing.empty and out_missing.shape[0] == 0
