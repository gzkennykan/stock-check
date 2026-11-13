# -*- coding: utf-8 -*-
"""P1 守卫：每日候选清单的纯函数。

覆盖点：
* ``_vr_percentile``：量比分位必须反映「当日**全市场**」的相对高低（最高 → 1.0），
  分母不得退化成「当日信号池」——那会让 `vr_pct<=0.80` 变成恒定砍掉 20% 信号。
* ``_fmt``：列名/格式转换不能错位（错位会让「量比分位」显示成「波动」这类灾难）。
* 漏斗顺序：先 ST、再成交额、再量比、最后龙虎榜（顺序影响剔掉的只数，属口径）。
* ``--record`` 落库：price 必须取当日 ``daily_kline.close``（不是清单自带 close）、
  无收盘价的标的必须丢弃、成员缩减时旧行必须被清掉且不碰 ``factor_top``。

🔴 证伪力：把 _vr_percentile 改成「全样本分位」而非当日分位 → 用例 1 红；
          把 _fmt 的列名顺序调换 → 用例 2 红；
          把 _build_record_frame 改用 df["close"] → 落库用例 1 红。
"""
from __future__ import annotations

import sys
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import config  # noqa: E402
import data.database as db  # noqa: E402
from tools.daily_picks import (  # noqa: E402
    _build_record_frame, _fmt, _vr_percentile, build_list, record_picks,
)


DAY = np.datetime64("2026-10-27", "ns")


def _panel(vols: dict, n: int = 40):
    """构造最小 panel：volume 数组长度 n，最后一天的量用来算量比。

    必须带 ``pos``：量比分位按「某一天」在全市场取数，而不是按调用方给的子集。
    """
    out = {}
    for sym, v in vols.items():
        arr = np.full(n, 100.0)
        arr[-1] = v
        out[sym] = {"volume": arr, "pos": {DAY: n - 1}}
    return out


def test_vr_percentile_is_cross_sectional():
    """量比最高的股票分位应为 1.0，最低的接近 0。"""
    vols = {"A": 100.0, "B": 200.0, "C": 50.0, "D": 400.0}
    pct = _vr_percentile(_panel(vols), DAY)

    assert pct["D"] == 1.0, f"量比最高应 pct=1.0，实际 {pct['D']}"
    assert pct["C"] < pct["A"] < pct["B"] < pct["D"]
    assert 0.0 < pct["C"] <= 0.25


def test_vr_percentile_skips_short_history():
    """历史不足 20 根的股票不参与（无法算 20 日均量）。"""
    panel = _panel({"A": 100.0}, n=40)
    panel["SHORT"] = {"volume": np.array([1.0] * 5), "pos": {DAY: 4}}
    pct = _vr_percentile(panel, DAY)
    assert "SHORT" not in pct and "A" in pct


def test_vr_percentile_uses_whole_market_not_signal_pool():
    """分母必须是**全市场**，不是当日信号池。

    两只信号票的量比是 1.2 / 1.5，但市场上还有 4 只量比 0.2~0.6 的票。
    全市场口径下它们的分位是 5/6 与 6/6；
    若退回「只在信号池内排名」，1.2 会被算成 0.5 —— 于是 `vr_pct<=0.80` 永远
    砍掉当日信号的 20%，与「量比相对全市场偏高就剔除」的研究口径不是一回事。
    """
    vols = {"S1": 120.0, "S2": 150.0, "M1": 20.0, "M2": 30.0, "M3": 40.0, "M4": 60.0}
    pct = _vr_percentile(_panel(vols), DAY)
    assert abs(pct["S1"] - 5 / 6) < 1e-9, f"S1 分位应基于全市场：{pct}"
    assert abs(pct["S2"] - 1.0) < 1e-9
    assert pct["S1"] > 0.7, "被信号池内排名抬低成 0.5 了（旧实现的症状）"


def test_vr_percentile_pool_scope_is_legacy():
    """``pool_syms`` 给定时退回旧口径（只在集合内排名）——留作 A/B 对照，勿用于生产。

    同一批数据：全市场口径下 S1=5/6≈0.83；池内口径下 S1=0.5（两只信号票里的低位）。
    这正是「恒定砍掉当日信号 20%」的来源。
    """
    vols = {"S1": 120.0, "S2": 150.0, "M1": 20.0, "M2": 30.0, "M3": 40.0, "M4": 60.0}
    market = _vr_percentile(_panel(vols), DAY)
    pool = _vr_percentile(_panel(vols), DAY, pool_syms={"S1", "S2"})
    assert abs(market["S1"] - 5 / 6) < 1e-9
    assert pool == {"S1": 0.5, "S2": 1.0}, pool


def test_build_list_rejects_unknown_vr_scope():
    """口径写错必须炸，不能默默退回某个默认（否则 A/B 会拿到同一份结果）。"""
    import pytest as _pytest
    with _pytest.raises(ValueError):
        build_list(vr_scope="market_typo")


def test_default_vr_scope_is_market():
    """生产默认必须是全市场口径（2026-11-06 定案）。

    回归防线：有人把默认改回 ``pool``，这里必须红 —— 否则会悄悄退回
    「恒定砍掉当日信号 20%」的旧行为，而且日志上看不出任何异常。
    """
    import inspect
    default = inspect.signature(build_list).parameters["vr_scope"].default
    assert default == "market", f"生产默认被改回了 {default!r}（应为 market）"


def test_fmt_column_order_and_units():
    """列名与单位：成交额转亿、涨幅转 %、龙虎榜转空/是。"""
    df = pd.DataFrame([{
        "code": "000001", "name": "测试", "industry": "银行",
        "close": 10.0, "ret20": 0.10, "dist_ma20": -0.05,
        "vr_pct": 0.42, "vol20": 0.03, "amt20": 2.5e8,
        "lhb": True, "score": 1.234,
    }])
    s = _fmt(df)
    head = s.splitlines()[0]
    for col in ("代码", "名称", "行业", "收盘", "20日涨幅", "距MA20",
                "量比分位", "20日波动", "日均成交额(亿)", "龙虎榜30日", "综合分"):
        assert col in head, f"表头缺列 {col}"
    row = s.splitlines()[-1]
    assert "10.0%" in row, f"20日涨幅未转百分比: {row}"
    assert "2.5" in row, f"成交额未转亿: {row}"
    assert "是" in row, f"龙虎榜标记错误: {row}"


# ─────────────────── --record（候选落库）───────────────────
# 🔴 证伪力：把 _build_record_frame 改成用 df["close"] 当 price → 用例 1 红；
#           改成「无收盘价也照写」→ 用例 2 红。

TEST_DATE = "2026-08-20"          # 库内确有 K 线、且历史无 daily_picks 行
_LOCK_HINTS = ("could not set lock", "conflicting lock",
               "being used by another process", "winerror 32",
               "另一个程序正在使用此文件")


def _skip_if_db_locked():
    """库被应用独占时跳过（环境不可用 ≠ 断言失败）；其余异常照常抛出。"""
    try:
        con = duckdb.connect(str(config.DB_PATH), read_only=False)
        con.close()
    except (duckdb.IOException, OSError) as exc:
        if any(h in str(exc).lower() for h in _LOCK_HINTS):
            pytest.skip(f"DuckDB 被其它进程独占（应用可能正在运行），跳过：{exc}")
        raise


def test_build_record_frame_uses_close_map_not_df_close():
    """price 必须取「当日 daily_kline.close」，不能用清单自带的 close。"""
    df = pd.DataFrame([
        {"code": "000001", "name": "甲", "close": 999.0, "score": 1.5},
    ])
    out = _build_record_frame(df, {"000001": 10.25})
    assert len(out) == 1
    assert abs(float(out.loc[0, "price"]) - 10.25) < 1e-12, \
        f"price 取了清单的 close（{out.loc[0, 'price']}），应为库内收盘 10.25"
    assert out.loc[0, "name"] == "甲"
    assert abs(float(out.loc[0, "score"]) - 1.5) < 1e-12


def test_build_record_frame_drops_missing_close():
    """当日无收盘价（停牌等）的标的不许进库 —— signal_price 不能为空。"""
    df = pd.DataFrame([
        {"code": "000001", "name": "甲", "close": 1.0, "score": 1.0},
        {"code": "000002", "name": "乙", "close": 2.0, "score": 2.0},
    ])
    out = _build_record_frame(df, {"000001": 10.0})
    assert list(out["code"]) == ["000001"], f"缺收盘价的标的不应入库: {list(out['code'])}"


def test_record_picks_price_and_full_replace():
    """真库集成：写入后 signal_price == 当日 close；再跑一次成员变少时旧行被清掉，
    且不碰 factor_top。"""
    _skip_if_db_locked()

    conn = db.get_connection()
    try:
        kl = conn.execute(
            "SELECT symbol, close FROM daily_kline "
            "WHERE trade_date = CAST(? AS DATE) AND close IS NOT NULL "
            "ORDER BY symbol LIMIT 3", [TEST_DATE]).fetchall()
        pre_dp = conn.execute(
            "SELECT COUNT(*) FROM signal_records "
            "WHERE signal_date = CAST(? AS DATE) AND source = 'daily_picks'",
            [TEST_DATE]).fetchone()[0]
        pre_top = conn.execute(
            "SELECT COUNT(*) FROM signal_records "
            "WHERE signal_date = CAST(? AS DATE) AND source = 'factor_top'",
            [TEST_DATE]).fetchone()[0]
    finally:
        conn.close()

    if len(kl) < 2:
        pytest.skip(f"{TEST_DATE} 在库内 K 线不足 2 只，无法验证")
    if pre_dp:
        pytest.skip(f"{TEST_DATE} 已有 daily_picks 记录，避免覆盖真实数据")

    kmap = {str(s).strip(): float(c) for s, c in kl}
    codes = list(kmap)[:2]

    def _mk(cs):
        return pd.DataFrame([{"code": c, "name": "测试", "close": 0.0,
                              "score": float(i)} for i, c in enumerate(cs)])

    try:
        n1 = record_picks(_mk(codes), TEST_DATE)
        assert n1 == 2, f"应写入 2 行，实际 {n1}"

        conn = db.get_connection()
        try:
            got = conn.execute(
                "SELECT symbol, signal_price FROM signal_records "
                "WHERE signal_date = CAST(? AS DATE) AND source = 'daily_picks'",
                [TEST_DATE]).fetchall()
            top_now = conn.execute(
                "SELECT COUNT(*) FROM signal_records "
                "WHERE signal_date = CAST(? AS DATE) AND source = 'factor_top'",
                [TEST_DATE]).fetchone()[0]
        finally:
            conn.close()

        assert len(got) == 2
        for sym, price in got:
            assert abs(float(price) - kmap[str(sym).strip()]) < 1e-9, \
                f"{sym} 的 signal_price 与当日 close 不一致"
        assert top_now == pre_top, \
            f"record_picks 动了 factor_top（{pre_top} → {top_now}）"

        # 成员缩减 → 旧成员必须被清掉（完整替换，不是并集）
        n2 = record_picks(_mk(codes[:1]), TEST_DATE)
        assert n2 == 1
        conn = db.get_connection()
        try:
            left = conn.execute(
                "SELECT symbol FROM signal_records "
                "WHERE signal_date = CAST(? AS DATE) AND source = 'daily_picks'",
                [TEST_DATE]).fetchall()
        finally:
            conn.close()
        assert [str(r[0]) for r in left] == [codes[0]], \
            f"旧成员未被清掉，残留: {[str(r[0]) for r in left]}"
    finally:
        conn = db.get_connection()
        try:
            conn.execute(
                "DELETE FROM signal_records "
                "WHERE signal_date = CAST(? AS DATE) AND source = 'daily_picks'",
                [TEST_DATE])
        finally:
            conn.close()


def test_empty_list_keeps_column_contract_and_exports_csv(monkeypatch, tmp_path):
    """空仓日：空清单必须带列名，且 ``--csv`` 仍要落盘。

    🔴 证伪力（2026-11-13 空仓日两连击，两个都真实发生过）
    * 去掉 ``--csv`` 的前置导出 → 断言 ``out_csv.exists()`` 红：文件根本没生成，
      而日志仍打印「清单仍导出供察看」（假承诺）。
    * 空清单退回零列 DataFrame → 断言表头红：落盘是无表头空文件，
      下游 ``pd.read_csv`` 抛 ``EmptyDataError``，邮件链在「空仓」这个**非异常**分支上断掉。
    """
    import tools.daily_picks as dp

    empty = dp._empty_picks("2026-11-13")          # 用生产构造函数，别在测试里复刻
    assert list(empty.columns) == dp._PICK_COLUMNS, \
        f"空清单丢列名 → 下游 read_csv 抛 EmptyDataError: {list(empty.columns)}"
    assert empty.attrs["signal_date"] == "2026-11-13"
    # 只替换取数，main() 的落盘/判空逻辑照常执行（要测的正是后者）
    monkeypatch.setattr(dp, "build_list", lambda **kw: empty)

    out_csv = tmp_path / "daily_picks_20261113.csv"
    rc = dp.main(["--top", "30", "--csv", str(out_csv)])

    assert rc == 0
    assert out_csv.exists(), "空仓日也必须导出 CSV（邮件要用它渲染空仓版）"
    back = pd.read_csv(out_csv, dtype={"code": str})       # 无表头会在这里抛 EmptyDataError
    assert back.empty
    assert list(back.columns) == dp._PICK_COLUMNS, \
        f"表头缺失或列序变了: {list(back.columns)}"

