"""基准指数取数回归测试（P0 修复：基准指数取不到）。

背景
----
旧实现把基准指数当个股去 daily_kline 取（symbol='000300' 在 daily_kline 为 0 行，
000905 会与厦门港务撞主键），导致 fetch_benchmark 永远空 → 超额/Alpha/Beta 整行消失。

修复：指数独立存 index_daily 表，symbol 用市场限定形式 sh000300/sh000905；
fetch_benchmark / signal_tracker 改走 get_index_kline + resolve_index_symbol。

本测试**不联网**：依赖 tools/build_index_daily.py 已把 index_daily 灌入本地 DuckDB
（DB 已存在前提下通过，符合任务要求）。
"""
import sys
from pathlib import Path

import duckdb
import pandas as pd
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import config  # noqa: E402
import data.database as db  # noqa: E402
from data.fetcher import fetch_benchmark  # noqa: E402
from data.signal_tracker import _series_fwd_return, get_index_kline, resolve_index_symbol  # noqa: E402

# 库被独占时的错误文案特征（DuckDB 单写者模型 / Windows 文件锁）
_LOCK_HINTS = ("could not set lock", "conflicting lock", "being used by another process",
               "winerror 32", "另一个程序正在使用此文件")


def _skip_if_db_locked():
    """库被应用独占时 **跳过**（而非失败）。

    本机 Streamlit 应用常年开着，而 DuckDB 是单写者：应用运行时库被独占
    （``IOException: Could not set lock on file ... Conflicting lock is held``）。
    这属于「环境不可用」，不是断言失败 —— 若不处理，这批测试会随机变红。
    判定法沿用项目约定：直接试 ``duckdb.connect(read_only=False)``。

    🔴 只识别锁异常，其余异常**照常抛出**。绝不写成 ``except Exception: skip``
    —— 那会把真正的断言/配置错误一起吞掉，比 flaky 更糟。
    """
    try:
        con = duckdb.connect(str(config.DB_PATH), read_only=False)
        con.close()
    except (duckdb.IOException, OSError) as exc:
        msg = str(exc).lower()
        if any(h in msg for h in _LOCK_HINTS):
            pytest.skip(f"DuckDB 被其它进程独占（应用可能正在运行），跳过：{exc}")
        raise


def test_resolve_index_symbol_consistent():
    """'000300' / 'sh000300' / '沪深300' 三者解析一致；未知 code 抛错。"""
    a = resolve_index_symbol("000300")
    b = resolve_index_symbol("sh000300")
    c = resolve_index_symbol("沪深300")
    assert a == b == c == "sh000300"

    # 中证500 同样
    assert resolve_index_symbol("000905") == "sh000905"
    assert resolve_index_symbol("中证500") == "sh000905"

    # 未知裸码 / 未知市场限定 / 未知中文名 都应抛 ValueError
    for bad in ("000001", "sh999999", "上证综指", "", None):
        with pytest.raises(ValueError):
            resolve_index_symbol(bad)


def test_index_symbols_matches_config():
    """database.INDEX_SYMBOLS 与 config.BENCHMARK_INDEXES 单一事实来源一致。"""
    assert db.INDEX_SYMBOLS is config.BENCHMARK_INDEXES
    assert db.INDEX_SYMBOLS == {
        "000300": ("sh000300", "沪深300"),
        "000905": ("sh000905", "中证500"),
    }


def test_index_daily_rows_and_level():
    """index_daily 两 symbol 行数 > 0，且 close 为指数级（> 1000，非个股个位数）。"""
    _skip_if_db_locked()
    for sym in ("sh000300", "sh000905"):
        df = db.get_index_kline(sym)
        assert not df.empty, f"{sym} 在 index_daily 应为非空"
        assert df["close"].iloc[-1] > 1000, f"{sym} close 应为指数级，而非个股个位数"


def test_fetch_benchmark_shape():
    """fetch_benchmark('000300') 返回含 close 列、index 升序的 DataFrame。"""
    _skip_if_db_locked()
    df = fetch_benchmark("000300", "2026-01-01", "2026-09-21")
    assert isinstance(df, pd.DataFrame)
    assert "close" in df.columns
    assert len(df) > 0
    assert df.index.is_monotonic_increasing

    # 末行 close 应接近真实沪深300（约 4539.565）
    assert 4000 < float(df["close"].iloc[-1]) < 5000

    # 中证500 同样非空、指数级
    df2 = fetch_benchmark("000905", "2026-01-01", "2026-09-21")
    assert "close" in df2.columns
    assert len(df2) > 0
    assert float(df2["close"].iloc[-1]) > 1000


def test_signal_tracker_fwd_return_non_null():
    """signal_tracker 取数路径通：get_index_kline + _series_fwd_return 算出非 None。"""
    _skip_if_db_locked()
    kl = get_index_kline(resolve_index_symbol("000300"), "2026-01-01", "2026-09-21")
    assert not kl.empty
    fr = _series_fwd_return(kl, kl.index[-10], 5)
    assert fr is not None
