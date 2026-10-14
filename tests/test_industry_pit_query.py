"""③-2 PIT 行业分类：``get_industry_stocks_from_db`` 的 as-of 分支 + 回填工具纯函数 的测试。

本文件**不联网、不连生产库**：所有数据库交互都被 monkeypatch 成假对象，接口取数被
替换为 stub。仅验证「分支语义」「参数透传」「变换不丢时间维度」这三件事。

🔴 证伪力映射（把被测实现改坏，下列断言必变红）
------------------------------------------------
* 删掉 ``get_industry_stocks_from_db`` 的 ``if as_of is not None:`` 分支（退回一律 legacy）
    → ``test_asof_branch_delegates_verbatim`` 变红（不再转调，且误触 legacy 连接）。
* 让 ``build_pit_frame`` 改成对 ``symbol`` 做 ``groupby.last()``
    → ``test_build_pit_frame_keeps_all_start_dates_no_groupby_last`` 变红（每股只剩 1 行）。
* 让 ``build_pit_frame`` 取 ``_map_sw_code_to_names(code)[1]``（二级名）
    → ``test_build_pit_frame_industry_name_is_level_one`` 变红。
* 让 ``default_fetch`` 去掉 try/finally 还原
    → ``test_default_fetch_patches_verify_and_restores`` 变红（send 未还原）。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import data.database as database
import data.industry_db as industry_db
import tools.backfill_industry_pit as bf


# ───────────────────────── 假连接 ─────────────────────────

class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _FakeConn:
    """最小 DuckDB 连接替身：记录执行过的 SQL，返回预设行。"""

    def __init__(self, rows):
        self._rows = rows
        self.executed: list[tuple] = []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        return _FakeResult(self._rows)

    def close(self):
        pass


def _sample_raw() -> pd.DataFrame:
    """一份形状与接口一致的合成原始表（含同一 symbol 的多个 start_date）。"""
    return pd.DataFrame({
        "symbol": ["000001", "000001", "000002", "000003"],
        "start_date": ["1991-04-03", "2021-07-30", "1991-01-29", "2014-02-21"],
        "industry_code": ["440101", "480301", "430101", "2701"],
        "update_time": ["2015-10-27", "2025-12-15", "2015-10-27", "2024-09-27"],
    })


# ───────────────────────── 1. as_of=None 走 legacy，不转调 asof ─────────────────────────

def test_legacy_branch_does_not_call_asof(monkeypatch):
    """``as_of=None`` → 走 legacy LIKE 分支，**绝不**调用 get_industry_stocks_asof。"""
    calls = []

    def _spy(name, as_of):
        calls.append((name, as_of))
        return ["SHOULD_NOT_BE_USED"]

    monkeypatch.setattr(database, "get_industry_stocks_asof", _spy, raising=False)

    fake = _FakeConn([("000001",), ("600519",)])
    monkeypatch.setattr(industry_db, "get_connection", lambda read_only=False: fake)
    monkeypatch.setattr(industry_db, "_table_exists", lambda conn, t: True)

    out = industry_db.get_industry_stocks_from_db("电子")

    assert out == ["000001", "600519"]
    assert calls == []                       # 关键断言：未转调 as_of 版本
    sql, params = fake.executed[0]
    assert "LIKE" in sql.upper()             # 确实走模糊匹配
    assert params == ["%电子%"]


# ───────────────────────── 2. as_of 给定 → 原样转调 ─────────────────────────

def test_asof_branch_delegates_verbatim(monkeypatch):
    """``as_of`` 给定 → 转调 get_industry_stocks_asof 且把入参**原样**透传。"""
    captured = {}

    def _spy(name, as_of):
        captured["name"] = name
        captured["as_of"] = as_of
        return ["PIT_RESULT"]

    monkeypatch.setattr(database, "get_industry_stocks_asof", _spy, raising=False)

    def _boom(read_only=False):
        raise AssertionError("as_of 分支不应触碰 legacy get_connection")

    monkeypatch.setattr(industry_db, "get_connection", _boom)

    out = industry_db.get_industry_stocks_from_db("电子", as_of="2020-06-30")

    assert out == ["PIT_RESULT"]
    assert captured == {"name": "电子", "as_of": "2020-06-30"}


def test_asof_none_is_default_signature(monkeypatch):
    """默认参数 ``as_of=None``：不传与显式传 None 行为一致（都走 legacy）。"""
    monkeypatch.setattr(database, "get_industry_stocks_asof",
                        lambda *a, **k: pytest.fail("as_of=None 不应转调"),
                        raising=False)
    fake = _FakeConn([("000002",)])
    monkeypatch.setattr(industry_db, "get_connection", lambda read_only=False: fake)
    monkeypatch.setattr(industry_db, "_table_exists", lambda conn, t: True)

    assert industry_db.get_industry_stocks_from_db("电子", as_of=None) == ["000002"]
    assert industry_db.get_industry_stocks_from_db("电子") == ["000002"]


# ───────────────────────── 3. 回填纯函数：保留全部 start_date ─────────────────────────

def test_build_pit_frame_keeps_all_start_dates_no_groupby_last():
    """逐行保留：输出行数 == 输入行数，同一 symbol 的多个 start_date 全在。"""
    raw = _sample_raw()
    out = bf.build_pit_frame(raw)

    assert list(out.columns) == bf._OUTPUT_COLS
    assert len(out) == len(raw)              # 不做 groupby.last 塌缩

    d1 = out[out["symbol"] == "000001"]
    assert sorted(d1["start_date"]) == ["1991-04-03", "2021-07-30"]   # start_date 未被丢弃

    # 全量 start_date 集合与输入完全一致（一个都不少）
    assert set(out["start_date"]) == set(raw["start_date"])


def test_build_pit_frame_industry_name_is_level_one():
    """industry_name 取一级行业名（``_map_sw_code_to_names(...)[0]``）。"""
    out = bf.build_pit_frame(_sample_raw())
    # 按 (symbol, industry_code) 逐行断言（同一 symbol 有多行，不能用 dict 覆盖）
    lookup = {(r.symbol, r.industry_code): r.industry_name for r in out.itertuples()}

    assert lookup[("000003", "2701")] == "电子"        # 一级「电子」，不是二级「半导体」
    assert lookup[("000002", "430101")] == "房地产"    # 43→一级「房地产」
    assert lookup[("000001", "480301")] == "非银金融"   # 48→一级「非银金融」
    # 44xxxx 前缀不在映射表 → 兜底为 6 位代码本身（与 stock_info.industry 口径一致）
    assert lookup[("000001", "440101")] == "440101"
    # 取 [1] 就会得到二级名；本函数必须取 [0]
    assert "半导体" not in set(out["industry_name"])


def test_build_pit_frame_empty_and_missing_cols():
    """空输入 → 空表但列齐全；缺必需列 → 响亮抛 ValueError。"""
    empty = bf.build_pit_frame(pd.DataFrame())
    assert empty.empty and list(empty.columns) == bf._OUTPUT_COLS
    assert bf.build_pit_frame(None).empty

    bad = _sample_raw().drop(columns=["start_date"])
    with pytest.raises(ValueError):
        bf.build_pit_frame(bad)


# ───────────────────────── 4. summarize ─────────────────────────

def test_summarize_counts_and_pk_duplicates():
    """行数 / symbol 数 / start_date 数 / PK 重复行数。"""
    out = bf.build_pit_frame(_sample_raw())
    s = bf.summarize(out)
    assert s["rows"] == 4
    assert s["symbols"] == 3
    assert s["start_dates"] == 4
    assert s["pk_duplicates"] == 0

    dup = pd.concat([out, out.iloc[[0]]], ignore_index=True)   # 人为造一组 PK 重复
    assert bf.summarize(dup)["pk_duplicates"] == 1
    assert bf.summarize(pd.DataFrame())["rows"] == 0


# ───────────────────────── 5. 取数：SSL patch 且 finally 还原 ─────────────────────────

def test_default_fetch_patches_verify_and_restores(monkeypatch):
    """default_fetch 调用期间 patch ``requests.Session.send``，调用后必还原。"""
    import types
    import requests

    original_send = requests.Session.send
    seen = {}

    def _stub():
        seen["patched_send"] = requests.Session.send
        return pd.DataFrame({
            "symbol": ["000001"], "start_date": ["2021-07-30"],
            "industry_code": ["480101"], "update_time": ["2025-12-15"],
        })

    fake_ak = types.ModuleType("akshare")
    fake_ak.stock_industry_clf_hist_sw = _stub
    monkeypatch.setitem(sys.modules, "akshare", fake_ak)

    df = bf.default_fetch()

    assert seen["patched_send"] is not original_send     # 调用期间已注入 verify=False 的 send
    assert requests.Session.send is original_send        # finally 已还原，不污染全局
    assert list(df.columns) == bf._INPUT_COLS
