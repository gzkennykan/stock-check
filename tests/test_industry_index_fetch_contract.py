"""M16 —— ``fetch_industry_index`` 取数/处理分离契约守卫。

根因（为什么必须有这个文件）
----------------------------
``data/industry.py::fetch_industry_index`` 旧实现把 **akshare 取数 + 列解析 +
后处理** 全包在一个 ``try`` 里，``except Exception: return pd.DataFrame()``：

* 网络故障与「上游改版缺列」被混为一谈 —— 调用方无法区分「没数据」和「取数失败」；
* 更糟：缺 ``close``/``收盘价`` 列时 rename 循环空转，**静默返回没有 close 的
  残局 df**（错得悄无声息，同 ``zt_pool`` 位置兜底家族）。

M16 起（铁律 ㉙ 同族第四例，前三例 = northbound/lhb/industry-rotation ``21a264a``、
zt_pool ``4d2bec4``）：``try`` 只包取数（转 ``RuntimeError``），缺日期列/缺收盘列
**响亮 raise**。

akshare 1.18.64 ``stock_board_industry_index_ths`` 实证列名（本机 site-packages
源码）：11 列分支显式 ``[日期, 开盘价, 最高价, 最低价, 收盘价, 成交量, 成交额,
_, _, _, _]`` ⇒ **真实路径是中文列名**；``date`` 分支是防御码（当前版本不触发），
本文件两个分支都覆盖。

🔴 证伪力映射（把下列实现改坏，对应断言必变红 —— 请勿删除这些用例）
--------------------------------------------------------------------
* 恢复 ``except Exception: return pd.DataFrame()``（取数异常被吞）
  → ``test_network_failure_raises_runtime_error`` 变红；
* 删掉「缺日期列」的 ``else: raise``
  → ``test_missing_date_column_raises`` 变红；
* 删掉 rename 循环的 ``for...else: raise``（缺收盘列静默残局）
  → ``test_missing_close_column_raises`` 变红；
* 正常路径两例锁「修复不得改变现有语义」：DatetimeIndex + 排序 + close 列在位。
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from data import industry


# ───────────────────────────── 测试桩 ─────────────────────────────

def _cn_index_df(dates=("2026-10-10", "2026-10-08", "2026-10-09")):
    """akshare 11 列分支的**真实形态**（中文列名 + 尾部占位 ``_`` 列）。

    故意乱序传入，验证 ``sort_index()`` 生效。
    """
    return pd.DataFrame({
        "日期": list(dates),
        "开盘价": [10.0, 12.0, 11.0],
        "最高价": [11.0, 13.0, 12.0],
        "最低价": [9.5, 11.5, 10.5],
        "收盘价": [10.5, 12.5, 11.5],
        "成交量": [1000, 1200, 1100],
        "成交额": [1e7, 1.2e7, 1.1e7],
        "_": [0, 0, 0], "__": [0, 0, 0], "___": [0, 0, 0], "____": [0, 0, 0],
    })


@pytest.fixture
def stub_ths(monkeypatch):
    """把 ``akshare.stock_board_industry_index_ths`` 换成可编程假 fn。

    ``fetch_industry_index`` 内部 ``import akshare as ak`` 取的是同一模块对象，
    故 monkeypatch 模块属性即可被惰性导入看到（不联网、不碰生产库）。
    返回的假 fn 带两个属性：``.df``（要返回的 DataFrame，可换）与
    ``.calls``（记录调用 kwargs，供参数契约断言使用）。
    """
    calls = {}

    def _fake(**kwargs):
        calls.update(kwargs)
        return _fake.df

    _fake.df = _cn_index_df()
    _fake.calls = calls
    monkeypatch.setattr("akshare.stock_board_industry_index_ths", _fake)
    return _fake


# ───────────────────── 1. 承重用例：契约破坏必须响亮失败 ─────────────────────

def test_network_failure_raises_runtime_error(monkeypatch):
    """🔴 承重用例：取数异常 → ``RuntimeError``（旧实现吞掉返空 DataFrame）。"""

    def _boom(**kwargs):
        raise ConnectionError("模拟 d.10jqka.com.cn 不可达")

    monkeypatch.setattr("akshare.stock_board_industry_index_ths", _boom)
    with pytest.raises(RuntimeError, match="获取行业指数失败"):
        industry.fetch_industry_index("半导体及元件", "20261010")


def test_missing_date_column_raises(stub_ths):
    """🔴 承重用例：取数成功但缺日期列 → ValueError（不得静默当空数据）。"""
    bad = _cn_index_df().drop(columns=["日期"])
    stub_ths.df = bad
    with pytest.raises(ValueError, match="缺日期列"):
        industry.fetch_industry_index("半导体及元件", "20261010")


def test_missing_close_column_raises(stub_ths):
    """🔴 承重用例：有日期列但无 close/收盘价 → ValueError（旧实现静默残局）。"""
    bad = _cn_index_df().drop(columns=["收盘价"])
    stub_ths.df = bad
    with pytest.raises(ValueError, match="缺收盘列"):
        industry.fetch_industry_index("半导体及元件", "20261010")


# ───────────────────── 2. 正常路径：语义逐字不变 ─────────────────────

def test_happy_path_cn_columns(stub_ths):
    """真实上游形态：DatetimeIndex（名为「日期」）+ 升序 + close 列由收盘价改名。"""
    out = industry.fetch_industry_index("半导体及元件", "20261010")
    assert isinstance(out.index, pd.DatetimeIndex)
    assert out.index.name == "日期"
    assert out.index.is_monotonic_increasing, "必须 sort_index()"
    assert "close" in out.columns, "收盘价必须被改名为 close"
    assert "收盘价" not in out.columns
    assert out["close"].iloc[0] == 12.5          # 2026-10-08 的收盘价（排序后首行）
    # 其它业务列原样保留
    for c in ("开盘价", "最高价", "最低价", "成交量", "成交额"):
        assert c in out.columns


def test_happy_path_en_columns(stub_ths):
    """英文防御分支（date/.../close）：同样必须走通且不改语义。"""
    raw = _cn_index_df().rename(columns={"日期": "date", "收盘价": "close"})
    stub_ths.df = raw
    out = industry.fetch_industry_index("半导体及元件", "20261010")
    assert isinstance(out.index, pd.DatetimeIndex)
    assert out.index.name == "date"
    assert "close" in out.columns


def test_default_end_date_is_today(stub_ths):
    """end_date 缺省 → 传当天 YYYYMMDD（既有行为，修复不得改变）。"""
    today = datetime.now().strftime("%Y%m%d")
    industry.fetch_industry_index("半导体及元件")
    assert stub_ths.calls.get("end_date") == today
    assert stub_ths.calls.get("symbol") == "半导体及元件"
