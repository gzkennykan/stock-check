"""M14-B ``analyze_industry_rotation`` 按列名取列 + 缺列响亮穿透 的测试。

背景
----
旧实现用 ``raw.iloc[:, 1/3/4/5/6/8/9]`` **按位置**取 7 列，且整段包在
``try/except Exception: return None`` 里——上游一旦改版（少列/换序/换名），
表现为「行业轮动页面空白」而非报错。现改为按**列名**映射
（``data/industry.py::_ROTATION_SRC_MAP``，仅支持「即时」模式），
且映射逻辑移出 try：缺列 → ``raise ValueError`` 穿透调用方；取数失败仍返回 None。

本文件**不联网**：patch ``akshare.stock_fund_flow_industry`` 本体
（函数内惰性 ``import akshare as ak``，patch 模块属性即可生效）。

🔴 证伪力映射（把实现改回/改坏，对应断言必变红）
------------------------------------------------
* 映射改回 ``iloc[:, N]`` → ``test_rotation_survives_shuffled_columns`` 变红
  （列序打乱后数值错位、排名错乱）。
* 把映射逻辑挪回 try 内（except 重新吞缺列）
  → ``test_missing_column_raises_not_none`` 变红（返回 None 而非抛异常）。
* 取数异常也改成 raise → ``test_network_failure_still_returns_none`` 变红。
* 去掉 ``raw.empty`` 早退 → ``test_empty_raw_returns_none`` 变红（缺列校验先炸）。
"""
from __future__ import annotations

import sys
from pathlib import Path

import akshare
import pandas as pd
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from data.industry import analyze_industry_rotation  # noqa: E402

# 即时模式上游 11 列的标准顺序（akshare 1.18.64 stock_fund_flow.py:316-328）
_STD_COLS = ["序号", "行业", "行业指数", "行业-涨跌幅", "流入资金", "流出资金",
             "净额", "公司家数", "领涨股", "领涨股-涨跌幅", "当前价"]

# 打乱顺序：净额放第一列、领涨股-涨跌幅放第二列……旧 iloc 实现下数值会全部错位
_SHUFFLED_COLS = ["净额", "领涨股-涨跌幅", "当前价", "行业", "公司家数",
                  "行业-涨跌幅", "序号", "行业指数", "领涨股", "流出资金", "流入资金"]

# 三行行业资金流（数值两两不同，便于断言落位；净额降序：半导体 > 新能源 > 白酒）
_ROWS = [
    ("半导体", 2.5, 100.456, 50.123, 50.333, "中芯国际", 5.0),
    ("新能源", 3.1, 200.0, 150.0, 50.0, "宁德时代", 4.2),
    ("白酒", -1.2, 10.0, 30.0, -20.0, "贵州茅台", -0.5),
]


def _raw_df(columns, extra: dict | None = None) -> pd.DataFrame:
    """按给定列序构造上游 raw（即时模式 11 列，可额外加列）。"""
    data = {
        "序号": [1, 2, 3],
        "行业": [r[0] for r in _ROWS],
        "行业指数": [4000.1, 5000.2, 6000.3],
        "行业-涨跌幅": [r[1] for r in _ROWS],
        "流入资金": [r[2] for r in _ROWS],
        "流出资金": [r[3] for r in _ROWS],
        "净额": [r[4] for r in _ROWS],
        "公司家数": [100, 200, 300],
        "领涨股": [r[5] for r in _ROWS],
        "领涨股-涨跌幅": [r[6] for r in _ROWS],
        "当前价": [11.1, 22.2, 33.3],
    }
    if extra:
        data.update(extra)
    # 🔴 extra 列必须**真正进入列集合**：旧写法 `{c: data[c] for c in columns}` 只取
    #    `columns` 里的键，会把 extra 悄悄丢掉 —— 于是「上游多一列」用例实际仍在测
    #    标准 11 列，**名不副实、证伪力为零**（把实现改成「拒绝多列」它也不会红）。
    cols = list(columns) + [c for c in (extra or {}) if c not in columns]
    return pd.DataFrame({c: data[c] for c in cols})


def _patch_fetch(monkeypatch, fn):
    """把 ``akshare.stock_fund_flow_industry`` 换成桩；返回调用记录列表。"""
    calls: list[str] = []

    def _stub(symbol="即时"):
        calls.append(symbol)
        return fn()

    monkeypatch.setattr(akshare, "stock_fund_flow_industry", _stub)
    return calls


# ───────────────────────── 1. 承重：列序打乱数值仍正确 ─────────────────────────

def test_rotation_survives_shuffled_columns(monkeypatch):
    """列序打乱（净额第一列）→ 各列数值仍正确落位，排名仍为 1..N。"""
    calls = _patch_fetch(monkeypatch, lambda: _raw_df(_SHUFFLED_COLS))

    out = analyze_industry_rotation()

    assert calls == ["即时"], f"应以即时模式取数：{calls}"
    assert list(out.columns) == ["行业", "涨跌幅(%)", "流入资金(亿)", "流出资金(亿)",
                                 "净额(亿)", "领涨股", "领涨股涨幅(%)", "排名"]
    # 按净额降序：50.33 > 50.0 > -20.0
    assert out["行业"].tolist() == ["半导体", "新能源", "白酒"]
    assert out["排名"].tolist() == [1, 2, 3]
    assert out["涨跌幅(%)"].tolist() == [2.5, 3.1, -1.2]
    assert out["流入资金(亿)"].tolist() == [100.46, 200.0, 10.0]   # round(2)
    assert out["流出资金(亿)"].tolist() == [50.12, 150.0, 30.0]    # round(2)
    assert out["净额(亿)"].tolist() == [50.33, 50.0, -20.0]       # round(2)
    assert out["领涨股"].tolist() == ["中芯国际", "宁德时代", "贵州茅台"]
    assert out["领涨股涨幅(%)"].tolist() == [5.0, 4.2, -0.5]


# ───────────────────────── 2. 缺列必须响亮穿透 ─────────────────────────

def test_missing_column_raises_not_none(monkeypatch):
    """缺「净额」→ 必须 raise（不是返回 None），消息含该列名与实得列。"""
    cols = [c for c in _STD_COLS if c != "净额"]
    _patch_fetch(monkeypatch, lambda: _raw_df(cols))

    with pytest.raises(ValueError, match="净额") as ei:
        analyze_industry_rotation()
    msg = str(ei.value)
    assert "实得列" in msg and "流入资金" in msg, f"消息应含实得列清单：{msg}"


# ───────────────────────── 3. 上游多列免疫 ─────────────────────────

def test_extra_upstream_column_is_tolerated(monkeypatch):
    """上游多一列「备注」→ 不报错，且该列不出现在结果里。"""
    _patch_fetch(monkeypatch,
                 lambda: _raw_df(_STD_COLS, extra={"备注": ["a", "b", "c"]}))

    out = analyze_industry_rotation()

    assert "备注" not in out.columns
    assert out["行业"].tolist() == ["半导体", "新能源", "白酒"]


# ───────────────────────── 4. 取数失败仍返回 None ─────────────────────────

def test_network_failure_still_returns_none(monkeypatch):
    """取数抛 RuntimeError → 仍返回 None（证明没把取数失败也改成抛异常）。"""
    def _boom(symbol="即时"):
        raise RuntimeError("connection reset by peer")

    _patch_fetch(monkeypatch, _boom)

    assert analyze_industry_rotation() is None


def test_empty_raw_returns_none(monkeypatch):
    """上游空数据（有列无行）→ 维持既有早退：返回 None（不进列名校验）。"""
    _patch_fetch(monkeypatch, lambda: _raw_df(_STD_COLS).iloc[:0])

    assert analyze_industry_rotation() is None
