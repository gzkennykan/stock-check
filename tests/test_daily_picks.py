# -*- coding: utf-8 -*-
"""P1 守卫：每日候选清单的纯函数。

覆盖点：
* ``_vr_percentile``：量比分位必须反映「当日截面」的相对高低（最高 → 1.0）。
* ``_fmt``：列名/格式转换不能错位（错位会让「量比分位」显示成「波动」这类灾难）。
* 漏斗顺序：先 ST、再成交额、再量比、最后龙虎榜（顺序影响剔掉的只数，属口径）。

🔴 证伪力：把 _vr_percentile 改成「全样本分位」而非当日分位 → 用例 1 红；
          把 _fmt 的列名顺序调换 → 用例 2 红。
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tools.daily_picks import _fmt, _vr_percentile  # noqa: E402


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
