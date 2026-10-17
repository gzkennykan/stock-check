"""M14-A 按列名取列守卫 —— ggtj / jgmx 上游封装（**零网络、零生产库**）。

背景
----
``data.lhb._fetch_lhb_ggtj_sina`` / ``_fetch_lhb_jgmx_sina`` 原按**位置**（``iloc[:, N]``）
从上游取列：上游列序一旦漂移（akshare 改版 / ``read_html`` 表头变化），会**静默错列**——
不报错，只是数值张冠李戴地进库。M14-A 起改为**按列名**取列（与已改造的
``_fetch_lhb_daily_sina`` 同构的三段式：missing 检查 → ``raise ValueError`` → rename）：
列序打乱无所谓，缺列则响亮失败。

本文件用 monkeypatch 把 ``akshare.stock_lhb_ggtj_sina`` / ``akshare.stock_lhb_jgmx_sina``
换成桩（手法同 tests/test_lhb_dedupe.py：惰性 ``import akshare as ak`` 命中 sys.modules），
逐条钉死上述语义。

🔴 证伪力映射（把 data/lhb.py 两个函数的按列名映射改回 ``iloc[:, N]``，对应断言必变红）
------------------------------------------------------------------------------------
* ``test_ggtj_maps_columns_by_name_when_order_shuffled`` 变红（列序打乱 → 数值错列）；
* ``test_jgmx_maps_columns_by_name_when_order_shuffled`` 变红（同上）。
判别性反例（上游多一列不得报错）在按下标取列下恰好保持绿——它防的是另一类回退
（把「多列」也当成缺列误报），与位置/列名无关，属有意设计。

🔴 变量命名禁忌：本文件不得出现名为 ``ak`` 的变量（tests/test_akshare_api_names_exist.py
按 ``ak.<属性>`` 做全仓 AST 匹配，``ak = pd.DataFrame(...)`` 后取属性会被误报为接口漂移）。
"""
from __future__ import annotations

import sys
import types
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import data.lhb as lhb  # noqa: E402

# ───────────────────────── mock 基建 ─────────────────────────

def _fake_akshare(monkeypatch, *, ggtj_df=None, jgmx_df=None):
    """把 akshare 的两个龙虎榜接口换成返回固定 DataFrame 的桩（不导入真 akshare）。"""
    fake = types.ModuleType("akshare")
    fake.stock_lhb_ggtj_sina = lambda symbol="5": ggtj_df
    fake.stock_lhb_jgmx_sina = lambda: jgmx_df
    monkeypatch.setitem(sys.modules, "akshare", fake)


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _today_date():
    """``datetime.date`` 形态的今天——贴合上游 ``big_df["交易日期"].dt.date`` 的真实形态。"""
    return datetime.strptime(_today(), "%Y-%m-%d").date()


# ───────────────────────── ggtj 原始数据构造 ─────────────────────────

#: 打乱的列序（承重用例）：位置 0/2/3/4/5/6/7 与旧 ``iloc`` 语义完全错位
#: （iloc[:,0] 实际是「卖出席位数」、iloc[:,2] 是「股票代码」……按下标必错，按列名不会错）。
_GGTJ_COLUMNS_SHUFFLED = [
    "卖出席位数", "净额", "股票代码", "买入席位数",
    "累积卖出额", "上榜次数", "累积购买额", "股票名称",
]

#: 自然列序 + 上游多出一列「备注」（判别性反例：按列名天然免疫）。
_GGTJ_COLUMNS_WITH_EXTRA = [
    "股票代码", "股票名称", "上榜次数", "累积购买额",
    "累积卖出额", "净额", "买入席位数", "卖出席位数", "备注",
]

#: 缺「净额」但补一列「备注」占位到 8 列（过 shape 门，逼出 missing 检查）。
_GGTJ_COLUMNS_MISSING_NET_BUY = [
    "股票代码", "股票名称", "上榜次数", "累积购买额",
    "累积卖出额", "买入席位数", "卖出席位数", "备注",
]

#: 仅 7 列（自然列序缺「净额」，无占位）——过不了 shape 门，必须早退而非 raise。
_GGTJ_COLUMNS_NARROW = [
    "股票代码", "股票名称", "上榜次数", "累积购买额",
    "累积卖出额", "买入席位数", "卖出席位数",
]

_GGTJ_ROWS = [
    {
        "股票代码": " 000001 ",          # 带空格：验 astype(str).str.strip()
        "股票名称": "平安银行",
        "上榜次数": 5,
        "累积购买额": 100.5,
        "累积卖出额": 40.25,
        "净额": 60.25,
        "买入席位数": 3,
        "卖出席位数": 2,
    },
    {
        "股票代码": "600000",
        "股票名称": "浦发银行",
        "上榜次数": 10,
        "累积购买额": 200.0,
        "累积卖出额": 50.0,
        "净额": 150.0,
        "买入席位数": 5,
        "卖出席位数": 4,
    },
]


def _ggtj_frame(columns, *, drop=None, extra=None):
    """按指定列序构造 ggtj 原始返回（list-of-dicts + columns ⇒ 按键名取数、按列序排布）。"""
    rows = []
    for r in _GGTJ_ROWS:
        row = {k: v for k, v in r.items() if k != drop}
        if extra:
            row[extra[0]] = extra[1]
        rows.append(row)
    return pd.DataFrame(rows, columns=columns)


# ───────────────────────── jgmx 原始数据构造 ─────────────────────────

#: 打乱的列序：iloc[:,0] 实际是「机构席位买入额」、iloc[:,3] 是「股票代码」。
_JGMX_COLUMNS_SHUFFLED = [
    "机构席位买入额", "股票名称", "交易日期", "股票代码", "机构席位卖出额",
]

_JGMX_COLUMNS_WITH_EXTRA = [
    "股票代码", "股票名称", "交易日期", "机构席位买入额", "机构席位卖出额", "备注",
]

_JGMX_COLUMNS_MISSING_INST_SELL = [
    "股票代码", "股票名称", "交易日期", "机构席位买入额", "备注",
]

_JGMX_COLUMNS_NARROW = [
    "股票代码", "股票名称", "交易日期", "机构席位买入额",
]


def _jgmx_frame(columns, *, drop=None, extra=None, with_non_today=False):
    """按指定列序构造 jgmx 原始返回；``交易日期`` 用 date 对象（真实上游形态）。"""
    rows = [
        {"股票代码": " 000678 ", "股票名称": "A", "交易日期": _today_date(),
         "机构席位买入额": 1.5, "机构席位卖出额": 2.5},
        {"股票代码": "002866", "股票名称": "B", "交易日期": _today_date(),
         "机构席位买入额": 3.5, "机构席位卖出额": 4.5},
    ]
    if with_non_today:      # 非当天行：验当天过滤仍在
        rows.append({"股票代码": "600000", "股票名称": "C",
                     "交易日期": _today_date() - timedelta(days=1),
                     "机构席位买入额": 9.0, "机构席位卖出额": 9.5})
    out = []
    for r in rows:
        row = {k: v for k, v in r.items() if k != drop}
        if extra:
            row[extra[0]] = extra[1]
        out.append(row)
    return pd.DataFrame(out, columns=columns)


# ═══════════════════ 1. ggtj：按列名取列 ═══════════════════

def test_ggtj_maps_columns_by_name_when_order_shuffled(monkeypatch):
    """承重用例：列序打乱时，各业务列数值必须仍正确（位置索引会错、列名不会错）。

    证伪点：改回 ``iloc[:, N]`` → code 变成卖出席位数、onboard_days 变成股票代码 → 红。
    """
    _fake_akshare(monkeypatch, ggtj_df=_ggtj_frame(_GGTJ_COLUMNS_SHUFFLED))

    out = lhb._fetch_lhb_ggtj_sina()

    assert list(out.columns) == [
        "code", "onboard_days", "accum_buy", "accum_sell",
        "net_buy", "buy_seat_count", "sell_seat_count",
    ]
    assert len(out) == 2
    # code 经 strip；按 onboard_days 降序 → 600000(10) 在前
    assert out["code"].tolist() == ["600000", "000001"]
    assert out["onboard_days"].tolist() == [10, 5]
    by_code = {r["code"]: r for _, r in out.iterrows()}
    r1 = by_code["000001"]
    assert r1["accum_buy"] == 100.5
    assert r1["accum_sell"] == 40.25
    assert r1["net_buy"] == 60.25
    assert r1["buy_seat_count"] == 3
    assert r1["sell_seat_count"] == 2
    r2 = by_code["600000"]
    assert r2["accum_buy"] == 200.0
    assert r2["accum_sell"] == 50.0
    assert r2["net_buy"] == 150.0
    assert r2["buy_seat_count"] == 5
    assert r2["sell_seat_count"] == 4


def test_ggtj_raises_on_missing_column(monkeypatch):
    """缺列响亮失败：8 列（过 shape 门）但缺「净额」→ ValueError 且消息含该列名。"""
    _fake_akshare(monkeypatch,
                  ggtj_df=_ggtj_frame(_GGTJ_COLUMNS_MISSING_NET_BUY, drop="净额", extra=("备注", "n/a")))

    with pytest.raises(ValueError, match="净额") as ei:
        lhb._fetch_lhb_ggtj_sina()

    msg = str(ei.value)
    assert "龙虎榜上游列缺失" in msg and "实得列" in msg, f"错误消息格式应同兄弟函数：{msg!r}"


def test_ggtj_tolerates_extra_column(monkeypatch):
    """判别性反例：上游多一列「备注」不得报错（按列名天然免疫），且不外泄到输出。"""
    _fake_akshare(monkeypatch,
                  ggtj_df=_ggtj_frame(_GGTJ_COLUMNS_WITH_EXTRA, extra=("备注", "x")))

    out = lhb._fetch_lhb_ggtj_sina()   # 不得抛

    assert "备注" not in out.columns
    assert out["code"].tolist() == ["600000", "000001"]
    by_code = {r["code"]: r for _, r in out.iterrows()}
    assert by_code["000001"]["net_buy"] == 60.25
    assert by_code["600000"]["net_buy"] == 150.0


def test_ggtj_empty_raw_returns_empty(monkeypatch):
    """早退保留：上游返回空 DataFrame → 空 DataFrame（不进 missing 检查）。"""
    _fake_akshare(monkeypatch, ggtj_df=pd.DataFrame())

    out = lhb._fetch_lhb_ggtj_sina()

    assert out.empty


def test_ggtj_narrow_raw_returns_empty_not_raise(monkeypatch):
    """早退保留：仅 7 列（过不了 shape 门）→ 空 DataFrame，而非 ValueError。"""
    _fake_akshare(monkeypatch, ggtj_df=_ggtj_frame(_GGTJ_COLUMNS_NARROW, drop="净额"))

    out = lhb._fetch_lhb_ggtj_sina()

    assert out.empty


def test_ggtj_swallows_upstream_exception(monkeypatch):
    """吞异常策略保留：上游调用抛异常 → 吞成空 DataFrame（本轮不改变该策略）。"""
    fake = types.ModuleType("akshare")

    def _boom(symbol="5"):
        raise RuntimeError("upstream down")

    fake.stock_lhb_ggtj_sina = _boom
    monkeypatch.setitem(sys.modules, "akshare", fake)

    out = lhb._fetch_lhb_ggtj_sina()

    assert out.empty


# ═══════════════════ 2. jgmx：按列名取列 ═══════════════════

def test_jgmx_maps_columns_by_name_when_order_shuffled(monkeypatch):
    """承重用例：列序打乱 + 混入非当天行 → 当天行数值仍正确、非当天行被滤掉、date 列丢弃。

    证伪点：改回 ``iloc[:, N]`` → code 变成机构席位买入额、inst_buy 变成股票代码 → 红。
    """
    _fake_akshare(monkeypatch, jgmx_df=_jgmx_frame(_JGMX_COLUMNS_SHUFFLED, with_non_today=True))

    out = lhb._fetch_lhb_jgmx_sina()

    assert list(out.columns) == ["code", "inst_buy", "inst_sell"]
    # 当天过滤：600000（昨天）被滤掉；code 经 strip
    assert out["code"].tolist() == ["000678", "002866"]
    by_code = {r["code"]: r for _, r in out.iterrows()}
    assert by_code["000678"]["inst_buy"] == 1.5
    assert by_code["000678"]["inst_sell"] == 2.5
    assert by_code["002866"]["inst_buy"] == 3.5
    assert by_code["002866"]["inst_sell"] == 4.5


def test_jgmx_raises_on_missing_column(monkeypatch):
    """缺列响亮失败：5 列（过 shape 门）但缺「机构席位卖出额」→ ValueError 且消息含该列名。"""
    _fake_akshare(monkeypatch,
                  jgmx_df=_jgmx_frame(_JGMX_COLUMNS_MISSING_INST_SELL, drop="机构席位卖出额", extra=("备注", "n/a")))

    with pytest.raises(ValueError, match="机构席位卖出额") as ei:
        lhb._fetch_lhb_jgmx_sina()

    msg = str(ei.value)
    assert "龙虎榜上游列缺失" in msg and "实得列" in msg, f"错误消息格式应同兄弟函数：{msg!r}"


def test_jgmx_tolerates_extra_column(monkeypatch):
    """判别性反例：上游多一列「备注」不得报错（按列名天然免疫），且不外泄到输出。"""
    _fake_akshare(monkeypatch,
                  jgmx_df=_jgmx_frame(_JGMX_COLUMNS_WITH_EXTRA, extra=("备注", "x")))

    out = lhb._fetch_lhb_jgmx_sina()   # 不得抛

    assert "备注" not in out.columns
    assert out["code"].tolist() == ["000678", "002866"]
    by_code = {r["code"]: r for _, r in out.iterrows()}
    assert by_code["000678"]["inst_buy"] == 1.5
    assert by_code["002866"]["inst_sell"] == 4.5


def test_jgmx_empty_raw_returns_empty(monkeypatch):
    """早退保留：上游返回空 DataFrame → 空 DataFrame（不进 missing 检查）。"""
    _fake_akshare(monkeypatch, jgmx_df=pd.DataFrame())

    out = lhb._fetch_lhb_jgmx_sina()

    assert out.empty


def test_jgmx_narrow_raw_returns_empty_not_raise(monkeypatch):
    """早退保留：仅 4 列（过不了 shape 门）→ 空 DataFrame，而非 ValueError。"""
    _fake_akshare(monkeypatch, jgmx_df=_jgmx_frame(_JGMX_COLUMNS_NARROW, drop="机构席位卖出额"))

    out = lhb._fetch_lhb_jgmx_sina()

    assert out.empty


def test_jgmx_swallows_upstream_exception(monkeypatch):
    """吞异常策略保留：上游调用抛异常 → 吞成空 DataFrame（本轮不改变该策略）。"""
    fake = types.ModuleType("akshare")

    def _boom():
        raise RuntimeError("upstream down")

    fake.stock_lhb_jgmx_sina = _boom
    monkeypatch.setitem(sys.modules, "akshare", fake)

    out = lhb._fetch_lhb_jgmx_sina()

    assert out.empty


if __name__ == "__main__":       # pragma: no cover - 手动自检入口
    print("运行: pytest -k lhb_column_by_name")
