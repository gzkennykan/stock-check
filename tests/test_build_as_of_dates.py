"""build_as_of_dates 单元测试（data/ml_factors.py）。

覆盖:
  (a) 基础行为：n_periods / step / end_date，返回升序、数量正确、末位 = 最新合成日。
  (b) skip_recent：把窗口整体后移恰好 N 个交易日，最新返回日严格更旧。
  (c) n_periods 超过历史长度：返回能取到的全部，不抛异常。
  (d) 回归护栏：end_date=None 路径不得再抛 NameError（曾经因未导入
      get_latest_trading_date 而崩溃），且不触碰真实 DB。
  (e) 证伪：skip_recent 被忽略时该用例必然失败（结果必须 ≠ 不跳过的结果）。

不依赖真实 DB：get_connection 与 get_latest_trading_date 全部被 stub 替换。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import pandas as pd
import pytest

from data import ml_factors


# ── 合成数据：100 个交易日（business day），截止 2026-09-21，降序（最新在前）──
_SYN_ASC = list(pd.bdate_range(end="2026-09-21", periods=100))
SYN_DESC = _SYN_ASC[::-1]                       # 与 SQL «ORDER BY trade_date DESC» 一致
SYN_STR = [d.strftime("%Y-%m-%d") for d in SYN_DESC]  # 长度 100，索引 0 = 最新


class _StubResult:
    """同时支持主查询的 .df() 与 _table_exists 的 .fetchone()。"""

    def __init__(self, df: pd.DataFrame):
        self._df = df

    def df(self) -> pd.DataFrame:
        return self._df

    def fetchone(self):
        # 让 _table_exists 判定表存在，流程得以继续
        return (1,)


class _StubConn:
    """模拟 DuckDB 连接：按 trade_date <= ? 过滤，返回降序 DataFrame。"""

    def __init__(self, dates_desc, dates_str):
        self._dates = list(dates_desc)

    def execute(self, sql, params=None):
        ed = params[0] if params else None
        dates = self._dates
        if ed is not None:
            try:
                cutoff = pd.Timestamp(ed)
                dates = [d for d in self._dates if d <= cutoff]
            except Exception:
                dates = list(self._dates)
        return _StubResult(pd.DataFrame({"trade_date": dates}))

    def close(self):
        pass


@pytest.fixture
def stub_conn(monkeypatch):
    """替换 get_connection，使 SQL 走合成数据；真实 DB 永远不会被打开。"""
    conn = _StubConn(SYN_DESC, SYN_STR)
    monkeypatch.setattr(ml_factors, "get_connection", lambda read_only=False: conn)
    return conn


# (a) 基础行为
def test_no_skip_returns_ascending_and_correct_count(stub_conn):
    res = ml_factors.build_as_of_dates(n_periods=3, step=20, end_date="2026-09-21")

    # 返回类型与数量
    assert isinstance(res, list)
    assert len(res) == 3

    # 升序（字符串日期字典序 == 时间序）
    assert res == sorted(res)

    # 手算预期：desc 中按 step 取前 n_periods 个 → 索引 0,20,40，再反转成升序
    expected = [SYN_STR[40], SYN_STR[20], SYN_STR[0]]
    assert res == expected

    # 末位 = 最新合成日（手算，而非抄实现）
    assert res[-1] == SYN_STR[0]


# (b) skip_recent 精确后移 N 个交易日
def test_skip_recent_shifts_window_back_by_n(stub_conn):
    no_skip = ml_factors.build_as_of_dates(n_periods=3, step=20, end_date="2026-09-21")
    with_skip = ml_factors.build_as_of_dates(
        n_periods=3, step=20, end_date="2026-09-21", skip_recent=20
    )

    # 手算：pool = desc[20:]，取索引 0,20,40 → desc[20],desc[40],desc[60]，升序反转
    expected = [SYN_STR[60], SYN_STR[40], SYN_STR[20]]
    assert with_skip == expected

    # 最新返回日 = 手算值
    assert with_skip[-1] == SYN_STR[20]

    # 严格更旧：比不跳过的最新返回日（SYN_STR[0]）旧
    assert pd.Timestamp(with_skip[-1]) < pd.Timestamp(no_skip[-1])


# (c) n_periods 超过可用历史
def test_n_periods_exceeds_history_returns_what_available(stub_conn):
    res = ml_factors.build_as_of_dates(
        n_periods=500, step=1, end_date="2026-09-21"
    )
    assert isinstance(res, list)
    # 100 个历史日，step=1 → 全部返回，不超过可用数量
    assert len(res) == 100
    assert res == sorted(res)


# (d) 回归护栏：end_date=None 不得抛 NameError，且返回列表
def test_end_date_none_no_nameerror(stub_conn, monkeypatch):
    # get_latest_trading_date 内部走 database.get_connection（非 ml_factors 那份），
    # 必须一并 stub，既避免触碰真实 DB，也直接验证 NameError 已修复。
    monkeypatch.setattr(ml_factors, "get_latest_trading_date", lambda: "2026-09-21")

    res = ml_factors.build_as_of_dates(n_periods=3, end_date=None)
    assert isinstance(res, list)
    assert len(res) == 3
    assert res[-1] == SYN_STR[0]


# (e) 证伪：skip_recent 被忽略 → 此用例必败
def test_skip_recent_not_ignored(stub_conn):
    no_skip = ml_factors.build_as_of_dates(n_periods=3, step=20, end_date="2026-09-21")
    with_skip = ml_factors.build_as_of_dates(
        n_periods=3, step=20, end_date="2026-09-21", skip_recent=20
    )
    assert no_skip != with_skip
