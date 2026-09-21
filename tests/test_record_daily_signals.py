"""record_daily_signals 闭环接线测试（P0-5）。

验证点
------
(a) 幂等：同一 signal_date 连跑两次，signal_records 该日期行数不变。
(b) 完整替换：表内成员必须与当前排名口径**集合相等**（无被挤出的残留成员）。
    这是证伪型断言 —— 只看行数抓不到「行数对但成员错」，必须比集合。
(c) 记录的 signal_price 非空，且等于该股 signal_date 当日 daily_kline.close
    （闭环用的收盘价口径必须和前向收益计算一致，否则校验无意义）。
(d) factor_top 组的 score(composite) 均值 > factor_bottom 组
    （top 是前 top_n 高 composite，bottom 是后 top_n 低 composite，定义上必成立）。
(e) summarize_validation 对已记录且有前向数据的日期返回非空，
    且「平均超额%」至少有一项非 None
    （这条同时证明刚修好的基准链路 index_daily + get_index_kline 真的出值了）。

说明
----
测试会向真实 signal_records 写入 factor_top / factor_bottom（按
(signal_date, source) 完整替换，故可反复运行），不联网。
本机 Streamlit 常年开着而 DuckDB 是单写者 → 库可能被独占，此时**精确识别锁异常后
skip**（环境不可用 ≠ 断言失败）；其余异常照常抛出，绝不 `except Exception: skip`。
"""
import sys
from pathlib import Path

import duckdb
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import config  # noqa: E402
import data.database as db  # noqa: E402
import data.signal_tracker as st  # noqa: E402
import tools.record_daily_signals as rds  # noqa: E402
from data.factors import compute_composite_ranking  # noqa: E402

# 选一个库内确有前向数据（T+20）的交易日做闭环证明
TEST_DATE = "2026-08-20"
TOP_N = 50

_LOCK_HINTS = ("could not set lock", "conflicting lock", "being used by another process",
               "winerror 32", "另一个程序正在使用此文件")


def _skip_if_db_locked():
    """库被应用独占时跳过（详见模块 docstring）。只识别锁异常，其余照常抛出。"""
    try:
        con = duckdb.connect(str(config.DB_PATH), read_only=False)
        con.close()
    except (duckdb.IOException, OSError) as exc:
        if any(h in str(exc).lower() for h in _LOCK_HINTS):
            pytest.skip(f"DuckDB 被其它进程独占（应用可能正在运行），跳过：{exc}")
        raise


def _count_for(date: str) -> int:
    conn = db.get_connection()
    try:
        return conn.sql(
            "SELECT COUNT(*) n FROM signal_records WHERE signal_date = ?",
            params=[date]).fetchone()[0]
    finally:
        conn.close()


def _expected_sets(date: str, top_n: int):
    """返回 (top 期望集合, bottom 期望集合)，已按「当日有收盘价」过滤。

    与 tools/record_daily_signals.py::_build_records 的口径一致：无当日收盘价的
    symbol 会被丢弃，所以期望集合也必须先剔除它们，否则断言会误报。
    """
    rank = compute_composite_ranking(end_date=date)
    assert rank is not None and not rank.empty, "compute_composite_ranking 返回空"
    ordered = rank.sort_values("composite", ascending=False).reset_index(drop=True)

    conn = db.get_connection()
    try:
        kl = conn.sql("SELECT symbol FROM daily_kline WHERE trade_date = ?",
                      params=[date]).df()
    finally:
        conn.close()
    have_close = set(kl["symbol"].astype(str).str.strip().str.zfill(6))

    def _norm(df):
        s = df["symbol"].astype(str).str.strip().str.zfill(6)
        return set(s) & have_close

    return _norm(ordered.head(top_n)), _norm(ordered.tail(top_n))


def test_idempotent_record():
    """同一 signal_date 连跑两次，signal_records 该日期行数不变。"""
    _skip_if_db_locked()
    rc1 = rds.run(signal_date=TEST_DATE, top_n=TOP_N)
    assert rc1 == 0, f"首次记录返回非零: {rc1}"
    n1 = _count_for(TEST_DATE)
    assert n1 > 0, "首次运行后 signal_records 应为非空"

    rc2 = rds.run(signal_date=TEST_DATE, top_n=TOP_N)
    assert rc2 == 0, f"二次记录返回非零: {rc2}"
    n2 = _count_for(TEST_DATE)
    assert n2 == n1, f"幂等失败：首次 {n1} 行 ≠ 二次 {n2} 行"


def test_full_replace_evicts_stale_rows():
    """表内 top/bottom 成员必须与当前排名口径**集合相等**（证伪型）。

    旧实现只 INSERT OR REPLACE，不会删除被挤出 top_n/bottom_n 的旧成员 ——
    实测 2026-09-21 的 factor_bottom 曾因此涨到 101 行（多出的 603876 已不在
    当前 bottom100 内）。只看行数抓不到这类漂移，所以这里比的是集合。
    """
    _skip_if_db_locked()
    exp_top, exp_bottom = _expected_sets(TEST_DATE, TOP_N)

    assert rds.run(signal_date=TEST_DATE, top_n=TOP_N) == 0

    conn = db.get_connection()
    try:
        rows = conn.sql("SELECT source, symbol FROM signal_records WHERE signal_date = ?",
                        params=[TEST_DATE]).df()
    finally:
        conn.close()
    rows["symbol"] = rows["symbol"].astype(str).str.strip().str.zfill(6)

    for src, expect in (("factor_top", exp_top), ("factor_bottom", exp_bottom)):
        got = set(rows[rows["source"] == src]["symbol"])
        extra, missing = sorted(got - expect), sorted(expect - got)
        assert got == expect, (
            f"{src} 与当前口径不一致：多余残留 {extra}，缺失 {missing}")


def test_signal_price_matches_kline_close():
    """记录的 signal_price 非空，且等于 signal_date 当日 daily_kline.close。"""
    _skip_if_db_locked()
    assert rds.run(signal_date=TEST_DATE, top_n=TOP_N) == 0

    conn = db.get_connection()
    try:
        rec = conn.sql(
            "SELECT symbol, signal_price FROM signal_records "
            "WHERE signal_date = ? AND source = 'factor_top'",
            params=[TEST_DATE]).df()
        kline = conn.sql(
            "SELECT symbol, close FROM daily_kline WHERE trade_date = ?",
            params=[TEST_DATE]).df()
    finally:
        conn.close()

    assert not rec.empty, "factor_top 应有记录"
    assert rec["signal_price"].notna().all(), "signal_price 不得有空值"
    kmap = dict(zip(kline["symbol"].astype(str).str.strip(), kline["close"]))
    for _, r in rec.iterrows():
        sym = str(r["symbol"]).strip()
        assert sym in kmap, f"{sym} 当日无 kline"
        assert abs(float(r["signal_price"]) - float(kmap[sym])) < 1e-6, \
            f"{sym} signal_price 与当日 close 不一致"


def test_top_score_mean_gt_bottom():
    """factor_top 的 composite 均值应大于 factor_bottom（定义保证）。"""
    _skip_if_db_locked()
    assert rds.run(signal_date=TEST_DATE, top_n=TOP_N) == 0

    conn = db.get_connection()
    try:
        top = conn.sql(
            "SELECT AVG(score) a FROM signal_records "
            "WHERE signal_date = ? AND source = 'factor_top'",
            params=[TEST_DATE]).fetchone()[0]
        bottom = conn.sql(
            "SELECT AVG(score) a FROM signal_records "
            "WHERE signal_date = ? AND source = 'factor_bottom'",
            params=[TEST_DATE]).fetchone()[0]
    finally:
        conn.close()

    assert top is not None and bottom is not None
    assert float(top) > float(bottom), f"top 均值 {top} 应 > bottom 均值 {bottom}"


def test_summarize_validation_non_null_excess():
    """summarize_validation 非空，且『平均超额%』至少有一项非 None
    （证明基准链路 index_daily + get_index_kline 真的出值了）。"""
    _skip_if_db_locked()
    assert rds.run(signal_date=TEST_DATE, top_n=TOP_N) == 0

    summ = st.summarize_validation(forward_days=(5, 20))
    assert not summ.empty, "summarize_validation 应返回非空汇总"
    assert "平均超额%" in summ.columns
    excess = summ["平均超额%"].dropna()
    assert len(excess) > 0, "『平均超额%』应至少有一个非 None（基准链路出值）"
    assert summ["命中率%"].notna().any(), "『命中率%』应非空"
    assert summ["平均收益%"].notna().any(), "『平均收益%』应非空"
