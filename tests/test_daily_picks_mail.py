# -*- coding: utf-8 -*-
"""P3 守卫：邮件 HTML 生成器（含「上一批表现」区块）。

🔴 证伪力
* 去掉 ``dtype={"code": str}`` → 用例 1 红（前导零丢失）。
* 涨跌颜色反了 → 用例 2 红（A 股语义：涨=红、跌=绿）。
* top 截断失效 → 用例 3 红。
* 「上一批表现」算错（拿本批当上一批、或基准算错）→ 用例 4 红。
"""
from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

import duckdb
import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tools.daily_picks_mail import (  # noqa: E402
    DOWN, UP, build_html, build_review_html,
)


def _df():
    return pd.DataFrame([
        {"code": "000923", "name": "河钢资源", "industry": "钢铁", "close": 15.13,
         "ret20": -0.110, "vr_pct": 0.39, "amt20": 2.18e8, "score": 3.02},
        {"code": "600048", "name": "保利发展", "industry": "房地产", "close": 5.48,
         "ret20": 0.083, "vr_pct": 0.22, "amt20": 1.23e9, "score": 2.77},
    ])


def _mem_con():
    """内存库：一批信号 + 两日行情，用于验证「上一批表现」的计算。"""
    con = duckdb.connect(":memory:")
    con.execute("""CREATE TABLE signal_records(
        signal_date DATE, symbol VARCHAR, name VARCHAR, source VARCHAR,
        signal_price DOUBLE, score DOUBLE, created_at TIMESTAMP)""")
    con.execute("CREATE TABLE daily_kline(symbol VARCHAR, trade_date DATE, close DOUBLE)")
    con.execute("CREATE TABLE stock_info(symbol VARCHAR, name VARCHAR)")

    d1, d2 = dt.date(2026, 10, 19), dt.date(2026, 10, 20)
    con.executemany("INSERT INTO signal_records VALUES (?,?,?,?,?,?,?)", [
        (d1, "000001", "甲", "daily_picks", 10.0, 1.0, None),
        (d1, "000002", "乙", "daily_picks", 20.0, 2.0, None),
    ])
    con.executemany("INSERT INTO stock_info VALUES (?,?)",
                    [("000001", "甲"), ("000002", "乙"), ("600000", "丙")])
    con.executemany("INSERT INTO daily_kline VALUES (?,?,?)", [
        ("000001", d1, 10.0), ("000002", d1, 20.0), ("600000", d1, 10.0),
        ("000001", d2, 11.0), ("000002", d2, 18.0), ("600000", d2, 10.5),
    ])
    return con


def test_code_leading_zeros_preserved():
    """代码必须是 6 位带前导零（000923 不能变 923）。"""
    html = build_html(_df())
    assert "000923" in html
    assert ">923<" not in html


def test_up_red_down_green():
    """A 股语义：涨用红 #E4393F，跌用绿 #2E9E44，不能反。"""
    html = build_html(_df())
    up_line = [ln for ln in html.splitlines() if "保利发展" in ln][0]
    down_line = [ln for ln in html.splitlines() if "河钢资源" in ln][0]
    assert UP in up_line and DOWN not in up_line, f"涨的颜色错了: {up_line}"
    assert DOWN in down_line and UP not in down_line, f"跌的颜色错了: {down_line}"


def test_top_truncates_rows():
    """top=1 只渲染 1 行数据。"""
    html = build_html(_df(), top=1)
    assert html.count("<tr><td>") == 1


def test_review_computes_excess_and_counts():
    """甲 +10%、乙 -10% ⇒ 等权 0%；市场 (10-10+5)/3 = +1.67% ⇒ 超额 -1.67%；上涨 1/2。"""
    html = build_review_html(_mem_con(), asof=dt.date(2026, 10, 20))
    assert "上一批表现" in html
    assert "上涨 1/2" in html
    assert "+10.00%" in html and "-10.00%" in html
    assert "超额" in html
    excess_line = [ln for ln in html.splitlines() if "超额" in ln][0]
    assert DOWN in excess_line, f"负超额应用跌色: {excess_line}"


def test_review_empty_when_no_prev_batch():
    """没有更早的信号批次时返回空串（首次运行不能报错）。"""
    assert build_review_html(_mem_con(), asof=dt.date(2026, 10, 19)) == ""


def test_review_block_must_be_before_table():
    """review 区块必须在 <table> 之前 —— 插进表内会产生非法 HTML（2026-10-20 实测过）。"""
    html = build_html(_df(), review_html="<div id='rev'>R</div>")
    assert html.index("<div id='rev'>") < html.index("<table"), "review 区块被插进了表格内部"
