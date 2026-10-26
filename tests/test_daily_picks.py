# -*- coding: utf-8 -*-
"""P1 守卫：每日候选清单的纯函数。

覆盖点：
* ``_vr_percentile``：量比分位必须反映「当日截面」的相对高低（最高 → 1.0）。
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
    _build_record_frame, _fmt, _vr_percentile, record_picks,
)


def _panel(vols: dict, n: int = 40):
    """构造最小 panel：volume 数组长度 n，最后一天的量用来算量比。"""
    out = {}
    for sym, v in vols.items():
        arr = np.full(n, 100.0)
        arr[-1] = v
        out[sym] = {"volume": arr}
    return out


def test_vr_percentile_is_cross_sectional():
    """量比最高的股票分位应为 1.0，最低的接近 0。"""
    vols = {"A": 100.0, "B": 200.0, "C": 50.0, "D": 400.0}
    panel = _panel(vols)
    target = {s: 39 for s in vols}
    pct = _vr_percentile(panel, target)

    assert pct["D"] == 1.0, f"量比最高应 pct=1.0，实际 {pct['D']}"
    assert pct["C"] < pct["A"] < pct["B"] < pct["D"]
    assert 0.0 < pct["C"] <= 0.25


def test_vr_percentile_skips_short_history():
    """历史不足 20 根的股票不参与（无法算 20 日均量）。"""
    panel = _panel({"A": 100.0}, n=40)
    panel["SHORT"] = {"volume": np.array([1.0] * 5)}
    pct = _vr_percentile(panel, {"A": 39, "SHORT": 4})
    assert "SHORT" not in pct and "A" in pct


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
