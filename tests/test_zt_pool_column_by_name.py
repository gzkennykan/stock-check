"""M15-B 涨停池四上游封装按列名取列守卫 —— **零网络、零生产库**。

背景（M15-B）
------------
``data/zt_pool.py`` 的四个上游封装（``_fetch_zt_pool`` / ``_fetch_zt_strong`` /
``_fetch_zt_broken`` / ``_fetch_zt_previous``）原先按**位置兜底**取 code/name：
``raw.get("代码", raw.iloc[:, 0] ...)`` / ``raw.get("名称", raw.iloc[:, 1] ...)``。

akshare 1.18.64（``stock_feature/stock_ztb_em.py``）里四个上游都有**显式**
``temp_df.columns`` 赋值，列序恒为 0=序号 / 1=代码 / 3=名称：

* ``stock_zt_pool_em``         :24（columns :51）
* ``stock_zt_pool_strong_em``  :187（columns :214）
* ``stock_zt_pool_zbgc_em``    :357（columns :389）
* ``stock_zt_pool_previous_em``:110（columns :137）

⇒ 位置兜底是**错的死代码**：当前版本永远命中不了「代码/名称」列缺失，可一旦上游改版
真的缺列名，``iloc[:, 0]`` 静默填成序号、``iloc[:, 1]`` 静默填成代码 —— code/name
张冠李戴且无一声警报。M15-B 起删兜底，改为按列名 + 缺列 ``raise ValueError``
（消息范式同 ``data/lhb.py:109``）。

mock 手法同 tests/test_lhb_column_by_name.py：四个函数内部都是惰性
``import akshare as ak`` ⇒ monkeypatch ``sys.modules["akshare"]`` 即换桩。

🔴 证伪力映射（务必保留本节）
------------------------------------------------------------------------------------
把任一函数改回两种位置形态，对应的承重/缺列用例必变红：

* 形态 A（旧代码原样，``raw.get("代码", raw.iloc[:, 0] ...)``）：缺列用例变红
  （不再 raise，静默走位置兜底）；承重用例（乱序但列名齐全）**不变色**——
  ``.get`` 在列存在时本就按列名取，顺序无关。
* 形态 B（纯位置，``raw.iloc[:, 0]`` / ``raw.iloc[:, 1]``）：承重、缺列、多列
  判别性反例全部变红（位置 0=序号 或本用例的「名称」，数据整体错位）。

🔴 变量命名禁忌：本文件不得出现名为 ``ak`` 的变量（tests/test_akshare_api_names_exist.py
按 ``ak.<属性>`` 做全仓 AST 匹配，``ak = pd.DataFrame(...)`` 后取属性会被误报为接口漂移）。
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

import pandas as pd
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import data.zt_pool as zt

_DATE = "20241008"


# ───────────────────────── mock 基建 ─────────────────────────

def _fake_akshare(monkeypatch, *, zt_pool=None, zt_strong=None,
                  zt_broken=None, zt_previous=None):
    """把 akshare 的四个涨停池接口换成返回固定 DataFrame 的桩（不导入真 akshare）。"""
    fake = types.ModuleType("akshare")
    fake.stock_zt_pool_em = lambda date=None: zt_pool
    fake.stock_zt_pool_strong_em = lambda: zt_strong
    fake.stock_zt_pool_zbgc_em = lambda: zt_broken
    fake.stock_zt_pool_previous_em = lambda date=None: zt_previous
    monkeypatch.setitem(sys.modules, "akshare", fake)


def _frame(rows, columns, *, drop=None, extra=None):
    """按指定列序构造上游原始返回（list-of-dicts + columns ⇒ 按键名取数、按列序排布）。

    ``drop`` 同时从行数据与列序表中移除（否则 pandas 会造出全 NaN 占位列，缺列校验不触发）。
    """
    cols = [c for c in columns if c != drop]
    out = []
    for r in rows:
        row = {k: v for k, v in r.items() if k != drop}
        if extra:
            row[extra[0]] = extra[1]
        out.append(row)
    return pd.DataFrame(out, columns=cols)


# ───────────────────────── _fetch_zt_pool 原始数据构造 ─────────────────────────

#: 自然列序（照抄 akshare 1.18.64 stock_ztb_em.py:51 的前几列，含占位列 ``_``）。
_ZT_POOL_NATURAL = ["序号", "代码", "_", "名称", "最新价", "涨跌幅", "成交额",
                    "流通市值", "换手率", "连板数", "首次封板时间", "最后封板时间",
                    "封板资金", "炸板次数", "所属行业"]

#: 打乱的列序（承重用例）：0=名称 / 1=涨跌幅 / 2=流通市值 / 3=代码 / 4=``_``。
#: 旧 ``iloc[:, 0]`` 实取「名称」、旧 ``iloc[:, 1]`` 实取「涨跌幅」——按下标必错。
_ZT_POOL_SHUFFLED = ["名称", "涨跌幅", "流通市值", "代码", "_", "最新价", "成交额",
                     "换手率", "连板数", "首次封板时间", "最后封板时间", "封板资金",
                     "炸板次数", "所属行业"]

_ZT_POOL_ROWS = [
    {   # 代码带空格：验 astype(str).str.strip()
        "序号": 1, "代码": " 000001 ", "名称": "平安银行",
        "最新价": 12.34, "涨跌幅": 10.02, "成交额": 567890000.0,
        "流通市值": 123456789000.0, "换手率": 5.21, "连板数": 2,
        "首次封板时间": "092500", "最后封板时间": "093100",
        "封板资金": "1.23亿", "炸板次数": 1, "所属行业": "银行",
    },
    {
        "序号": 2, "代码": "600000", "名称": "浦发银行",
        "最新价": 9.87, "涨跌幅": 10.01, "成交额": 234560000.0,
        "流通市值": 98765432100.0, "换手率": 3.14, "连板数": 3,
        "首次封板时间": "093000", "最后封板时间": "100500",
        "封板资金": "4567万", "炸板次数": 0, "所属行业": "银行",
    },
]

# ═══════════════ 1. _fetch_zt_pool：按列名取列 ═══════════════

def test_zt_pool_maps_columns_by_name_when_order_shuffled(monkeypatch):
    """承重用例：列序打乱（0=名称/3=代码/插 ``_``）时 code/name 及全部业务列数值仍正确。

    证伪点：改回位置取列 → code 变成「平安银行」、name 变成涨跌幅 → 红。
    """
    _fake_akshare(monkeypatch, zt_pool=_frame(_ZT_POOL_ROWS, _ZT_POOL_SHUFFLED))

    out = zt._fetch_zt_pool(_DATE)

    # 列名与列序不得因本轮改造而改变
    assert list(out.columns) == [
        "code", "name", "pct_change", "price", "seal_fund", "turnover_rate",
        "float_mktcap", "zt_time", "first_zt_time", "break_count",
        "industry", "turnover", "consecutive_days",
        "seal_fund_raw", "seal_fund_val",
    ]
    assert len(out) == 2
    # code 经 strip（" 000001 " → "000001"）；乱序下仍按列名取到真实代码
    assert out["code"].tolist() == ["000001", "600000"]
    assert out["name"].tolist() == ["平安银行", "浦发银行"]
    by_code = {r["code"]: r for _, r in out.iterrows()}
    r1 = by_code["000001"]
    assert r1["pct_change"] == pytest.approx(10.02)
    assert r1["price"] == pytest.approx(12.34)
    assert r1["seal_fund"] == "1.23亿"
    assert r1["seal_fund_val"] == pytest.approx(12300.0)      # 1.23亿 → 万元
    assert r1["turnover_rate"] == pytest.approx(5.21)
    assert r1["break_count"] == 1 and r1["consecutive_days"] == 2
    assert r1["zt_time"] == "093100" and r1["industry"] == "银行"
    r2 = by_code["600000"]
    assert r2["seal_fund_val"] == pytest.approx(4567.0)       # 4567万 → 万元
    assert r2["consecutive_days"] == 3 and r2["break_count"] == 0


def test_zt_pool_raises_on_missing_code(monkeypatch):
    """缺列响亮失败：缺「代码」→ ValueError，消息含列名与实得列。"""
    _fake_akshare(monkeypatch,
                  zt_pool=_frame(_ZT_POOL_ROWS, _ZT_POOL_NATURAL, drop="代码"))

    with pytest.raises(ValueError, match="代码") as ei:
        zt._fetch_zt_pool(_DATE)

    msg = str(ei.value)
    assert "涨停池上游列缺失" in msg and "实得列" in msg, f"错误消息格式应同 data/lhb.py:109：{msg!r}"


def test_zt_pool_raises_on_missing_name(monkeypatch):
    """缺列响亮失败：缺「名称」→ ValueError，消息含列名与实得列。"""
    _fake_akshare(monkeypatch,
                  zt_pool=_frame(_ZT_POOL_ROWS, _ZT_POOL_NATURAL, drop="名称"))

    with pytest.raises(ValueError, match="名称") as ei:
        zt._fetch_zt_pool(_DATE)

    msg = str(ei.value)
    assert "涨停池上游列缺失" in msg and "实得列" in msg, f"错误消息格式应同 data/lhb.py:109：{msg!r}"


def test_zt_pool_tolerates_extra_column(monkeypatch):
    """判别性反例：上游多一列「备注」不得报错，且不外泄到输出。"""
    _fake_akshare(monkeypatch,
                  zt_pool=_frame(_ZT_POOL_ROWS, _ZT_POOL_NATURAL, extra=("备注", "x")))

    out = zt._fetch_zt_pool(_DATE)   # 不得抛

    assert "备注" not in out.columns
    assert out["code"].tolist() == ["000001", "600000"]
    assert out["name"].tolist() == ["平安银行", "浦发银行"]


def test_zt_pool_empty_raw_returns_empty(monkeypatch):
    """早退保留：上游返回空 DataFrame → 空 DataFrame（不进缺列校验）。"""
    _fake_akshare(monkeypatch, zt_pool=pd.DataFrame())

    out = zt._fetch_zt_pool(_DATE)

    assert out.empty


def test_zt_pool_swallows_upstream_exception(monkeypatch):
    """吞异常策略保留：上游调用抛异常 → 包成 RuntimeError 经 retry 重试后仍抛出
    （该函数既有策略与其余三个不同：不吞、raise RuntimeError）。"""
    def _boom(date=None):
        raise RuntimeError("upstream down")

    fake = types.ModuleType("akshare")
    fake.stock_zt_pool_em = _boom
    monkeypatch.setitem(sys.modules, "akshare", fake)

    with pytest.raises(RuntimeError):
        zt._fetch_zt_pool(_DATE)


# ───────────────────────── _fetch_zt_strong 原始数据构造 ─────────────────────────

_ZT_STRONG_NATURAL = ["序号", "代码", "_", "名称", "最新价", "涨停价", "涨跌幅",
                      "换手率", "流通市值", "所属行业", "涨停统计", "封板资金"]

#: 打乱的列序（承重用例）：0=名称 / 3=代码 / 插 ``_``。
_ZT_STRONG_SHUFFLED = ["名称", "涨停价", "换手率", "代码", "_", "涨跌幅",
                       "流通市值", "所属行业", "最新价", "涨停统计", "封板资金"]

_ZT_STRONG_ROWS = [
    {
        "序号": 1, "代码": " 300750 ", "名称": "宁德时代",
        "最新价": 188.5, "涨停价": 188.5, "涨跌幅": 20.0,
        "换手率": 8.88, "流通市值": 800000000000.0, "所属行业": "电池",
        "涨停统计": "3/3", "封板资金": "9.99亿",
    },
    {
        "序号": 2, "代码": "002594", "名称": "比亚迪",
        "最新价": 250.0, "涨停价": 250.0, "涨跌幅": 10.0,
        "换手率": 4.44, "流通市值": 700000000000.0, "所属行业": "汽车",
        "涨停统计": "2/2", "封板资金": "5678万",
    },
]


def test_zt_strong_maps_columns_by_name_when_order_shuffled(monkeypatch):
    """承重用例：列序打乱时 code/name 及 board_stat→consecutive_days 解析仍正确。

    证伪点：改回位置取列 → code 变成「宁德时代」、name 变成涨停价 → 红。
    """
    _fake_akshare(monkeypatch,
                  zt_strong=_frame(_ZT_STRONG_ROWS, _ZT_STRONG_SHUFFLED))

    out = zt._fetch_zt_strong()

    assert list(out.columns) == [
        "code", "name", "pct_change", "price", "limit_price", "turnover_rate",
        "float_mktcap", "industry", "board_stat", "seal_fund",
        "consecutive_days", "seal_fund_val",
    ]
    assert out["code"].tolist() == ["300750", "002594"]
    assert out["name"].tolist() == ["宁德时代", "比亚迪"]
    by_code = {r["code"]: r for _, r in out.iterrows()}
    assert by_code["300750"]["limit_price"] == pytest.approx(188.5)
    assert by_code["300750"]["board_stat"] == "3/3"
    assert by_code["300750"]["consecutive_days"] == 3     # str.extract(r'(\d+)')
    assert by_code["300750"]["seal_fund_val"] == pytest.approx(99900.0)
    assert by_code["002594"]["consecutive_days"] == 2
    assert by_code["002594"]["seal_fund_val"] == pytest.approx(5678.0)


def test_zt_strong_raises_on_missing_column(monkeypatch):
    """缺列响亮失败：缺「代码」→ ValueError，消息含列名与实得列。"""
    _fake_akshare(monkeypatch,
                  zt_strong=_frame(_ZT_STRONG_ROWS, _ZT_STRONG_NATURAL, drop="代码"))

    with pytest.raises(ValueError, match="代码") as ei:
        zt._fetch_zt_strong()

    msg = str(ei.value)
    assert "涨停池上游列缺失" in msg and "实得列" in msg, f"错误消息格式应同 data/lhb.py:109：{msg!r}"


def test_zt_strong_tolerates_extra_column(monkeypatch):
    """判别性反例：上游多一列「备注」不得报错，且不外泄到输出。"""
    _fake_akshare(monkeypatch,
                  zt_strong=_frame(_ZT_STRONG_ROWS, _ZT_STRONG_NATURAL, extra=("备注", "x")))

    out = zt._fetch_zt_strong()   # 不得抛

    assert "备注" not in out.columns
    assert out["code"].tolist() == ["300750", "002594"]


def test_zt_strong_empty_raw_returns_empty(monkeypatch):
    """早退保留：空 DataFrame → 空 DataFrame（不进缺列校验）。"""
    _fake_akshare(monkeypatch, zt_strong=pd.DataFrame())

    out = zt._fetch_zt_strong()

    assert out.empty


def test_zt_strong_swallows_upstream_exception(monkeypatch):
    """吞异常策略保留：上游调用抛异常 → 吞成空 DataFrame（本轮不改变该策略）。"""
    def _boom():
        raise RuntimeError("upstream down")

    fake = types.ModuleType("akshare")
    fake.stock_zt_pool_strong_em = _boom
    monkeypatch.setitem(sys.modules, "akshare", fake)

    out = zt._fetch_zt_strong()

    assert out.empty


# ───────────────────────── _fetch_zt_broken 原始数据构造 ─────────────────────────

_ZT_BROKEN_NATURAL = ["序号", "代码", "_", "名称", "最新价", "涨停价", "涨跌幅",
                      "换手率", "所属行业", "炸板次数", "成交额"]

#: 打乱的列序（承重用例）：0=名称 / 3=代码 / 插 ``_``。
_ZT_BROKEN_SHUFFLED = ["名称", "换手率", "所属行业", "代码", "_", "涨跌幅",
                       "最新价", "涨停价", "炸板次数", "成交额"]

_ZT_BROKEN_ROWS = [
    {
        "序号": 1, "代码": " 600519 ", "名称": "贵州茅台",
        "最新价": 1500.0, "涨停价": 1500.0, "涨跌幅": 10.0,
        "换手率": 1.23, "所属行业": "白酒", "炸板次数": 2, "成交额": 98000000.0,
    },
    {
        "序号": 2, "代码": "000858", "名称": "五粮液",
        "最新价": 140.0, "涨停价": 140.0, "涨跌幅": 9.99,
        "换手率": 3.21, "所属行业": "白酒", "炸板次数": 4, "成交额": 45000000.0,
    },
]


def test_zt_broken_maps_columns_by_name_when_order_shuffled(monkeypatch):
    """承重用例：列序打乱时 code/name 及 break_count/turnover 数值仍正确。

    证伪点：改回位置取列 → code 变成「贵州茅台」、name 变成换手率 → 红。
    """
    _fake_akshare(monkeypatch,
                  zt_broken=_frame(_ZT_BROKEN_ROWS, _ZT_BROKEN_SHUFFLED))

    out = zt._fetch_zt_broken()

    assert list(out.columns) == [
        "code", "name", "pct_change", "price", "limit_price", "turnover_rate",
        "industry", "break_count", "turnover",
    ]
    assert out["code"].tolist() == ["600519", "000858"]
    assert out["name"].tolist() == ["贵州茅台", "五粮液"]
    by_code = {r["code"]: r for _, r in out.iterrows()}
    assert by_code["600519"]["break_count"] == 2
    assert by_code["600519"]["turnover"] == pytest.approx(98000000.0)
    assert by_code["000858"]["break_count"] == 4


def test_zt_broken_raises_on_missing_column(monkeypatch):
    """缺列响亮失败：缺「代码」→ ValueError，消息含列名与实得列。"""
    _fake_akshare(monkeypatch,
                  zt_broken=_frame(_ZT_BROKEN_ROWS, _ZT_BROKEN_NATURAL, drop="代码"))

    with pytest.raises(ValueError, match="代码") as ei:
        zt._fetch_zt_broken()

    msg = str(ei.value)
    assert "涨停池上游列缺失" in msg and "实得列" in msg, f"错误消息格式应同 data/lhb.py:109：{msg!r}"


def test_zt_broken_tolerates_extra_column(monkeypatch):
    """判别性反例：上游多一列「备注」不得报错，且不外泄到输出。"""
    _fake_akshare(monkeypatch,
                  zt_broken=_frame(_ZT_BROKEN_ROWS, _ZT_BROKEN_NATURAL, extra=("备注", "x")))

    out = zt._fetch_zt_broken()   # 不得抛

    assert "备注" not in out.columns
    assert out["code"].tolist() == ["600519", "000858"]


def test_zt_broken_empty_raw_returns_empty(monkeypatch):
    """早退保留：空 DataFrame → 空 DataFrame（不进缺列校验）。"""
    _fake_akshare(monkeypatch, zt_broken=pd.DataFrame())

    out = zt._fetch_zt_broken()

    assert out.empty


def test_zt_broken_swallows_upstream_exception(monkeypatch):
    """吞异常策略保留：上游调用抛异常 → 吞成空 DataFrame（本轮不改变该策略）。"""
    def _boom():
        raise RuntimeError("upstream down")

    fake = types.ModuleType("akshare")
    fake.stock_zt_pool_zbgc_em = _boom
    monkeypatch.setitem(sys.modules, "akshare", fake)

    out = zt._fetch_zt_broken()

    assert out.empty


# ───────────────────────── _fetch_zt_previous 原始数据构造 ─────────────────────────

_ZT_PREVIOUS_NATURAL = ["序号", "代码", "_", "名称", "最新价", "涨停价", "涨跌幅",
                        "换手率", "所属行业", "昨涨停价", "昨日连板数"]

#: 打乱的列序（承重用例）：0=名称 / 3=代码 / 插 ``_``。
_ZT_PREVIOUS_SHUFFLED = ["名称", "换手率", "所属行业", "代码", "_", "涨跌幅",
                         "最新价", "昨涨停价", "昨日连板数"]

_ZT_PREVIOUS_ROWS = [
    {
        "序号": 1, "代码": " 601318 ", "名称": "中国平安",
        "最新价": 55.5, "涨停价": 55.5, "涨跌幅": 3.3,
        "换手率": 2.22, "所属行业": "保险", "昨涨停价": 53.8, "昨日连板数": 1,
    },
    {
        "序号": 2, "代码": "601628", "名称": "中国人寿",
        "最新价": 40.0, "涨停价": 40.0, "涨跌幅": -1.2,
        "换手率": 1.11, "所属行业": "保险", "昨涨停价": 40.5, "昨日连板数": 2,
    },
]


def test_zt_previous_maps_columns_by_name_when_order_shuffled(monkeypatch):
    """承重用例：列序打乱时 code/name 及 prev_zt_price/consecutive_days 仍正确。

    证伪点：改回位置取列 → code 变成「中国平安」、name 变成换手率 → 红。
    """
    _fake_akshare(monkeypatch,
                  zt_previous=_frame(_ZT_PREVIOUS_ROWS, _ZT_PREVIOUS_SHUFFLED))

    out = zt._fetch_zt_previous(_DATE)

    assert list(out.columns) == [
        "code", "name", "pct_change", "price", "prev_zt_price",
        "industry", "turnover_rate", "consecutive_days",
    ]
    assert out["code"].tolist() == ["601318", "601628"]
    assert out["name"].tolist() == ["中国平安", "中国人寿"]
    by_code = {r["code"]: r for _, r in out.iterrows()}
    assert by_code["601318"]["prev_zt_price"] == pytest.approx(53.8)
    assert by_code["601318"]["consecutive_days"] == 1
    assert by_code["601628"]["prev_zt_price"] == pytest.approx(40.5)
    assert by_code["601628"]["consecutive_days"] == 2


def test_zt_previous_raises_on_missing_column(monkeypatch):
    """缺列响亮失败：缺「代码」→ ValueError，消息含列名与实得列。"""
    _fake_akshare(monkeypatch,
                  zt_previous=_frame(_ZT_PREVIOUS_ROWS, _ZT_PREVIOUS_NATURAL, drop="代码"))

    with pytest.raises(ValueError, match="代码") as ei:
        zt._fetch_zt_previous(_DATE)

    msg = str(ei.value)
    assert "涨停池上游列缺失" in msg and "实得列" in msg, f"错误消息格式应同 data/lhb.py:109：{msg!r}"


def test_zt_previous_tolerates_extra_column(monkeypatch):
    """判别性反例：上游多一列「备注」不得报错，且不外泄到输出。"""
    _fake_akshare(monkeypatch,
                  zt_previous=_frame(_ZT_PREVIOUS_ROWS, _ZT_PREVIOUS_NATURAL, extra=("备注", "x")))

    out = zt._fetch_zt_previous(_DATE)   # 不得抛

    assert "备注" not in out.columns
    assert out["code"].tolist() == ["601318", "601628"]


def test_zt_previous_empty_raw_returns_empty(monkeypatch):
    """早退保留：空 DataFrame → 空 DataFrame（不进缺列校验）。"""
    _fake_akshare(monkeypatch, zt_previous=pd.DataFrame())

    out = zt._fetch_zt_previous(_DATE)

    assert out.empty


def test_zt_previous_swallows_upstream_exception(monkeypatch):
    """吞异常策略保留：上游调用抛异常 → 吞成空 DataFrame（本轮不改变该策略）。"""
    def _boom(date=None):
        raise RuntimeError("upstream down")

    fake = types.ModuleType("akshare")
    fake.stock_zt_pool_previous_em = _boom
    monkeypatch.setitem(sys.modules, "akshare", fake)

    out = zt._fetch_zt_previous(_DATE)

    assert out.empty


if __name__ == "__main__":       # pragma: no cover - 手动自检入口
    print("运行: pytest -k zt_pool_column_by_name")
