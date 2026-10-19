# -*- coding: utf-8 -*-
"""P3 守卫：邮件 HTML 生成器。

🔴 证伪力
* 如果哪天有人把 ``dtype={"code": str}`` 去掉 → 用例 1 红（前导零丢失）。
* 如果涨跌颜色反了 → 用例 2 红（A 股语义：涨=红、跌=绿）。
* 如果 top 截断失效 → 用例 3 红。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tools.daily_picks_mail import DOWN, UP, build_html  # noqa: E402


def _df():
    return pd.DataFrame([
        {"code": "000923", "name": "河钢资源", "industry": "钢铁", "close": 15.13,
         "ret20": -0.110, "vr_pct": 0.39, "amt20": 2.18e8, "score": 3.02},
        {"code": "600048", "name": "保利发展", "industry": "房地产", "close": 5.48,
         "ret20": 0.083, "vr_pct": 0.22, "amt20": 1.23e9, "score": 2.77},
    ])


def test_code_leading_zeros_preserved():
    """代码必须是 6 位带前导零（000923 不能变 923）。"""
    html = build_html(_df())
    assert "000923" in html
    assert ">923<" not in html


def test_up_red_down_green():
    """A 股语义：涨用红 #E4393F，跌用绿 #2E9E44，不能反。"""
    html = build_html(_df())
    up_line = [l for l in html.splitlines() if "保利发展" in l][0]
    down_line = [l for l in html.splitlines() if "河钢资源" in l][0]
    assert UP in up_line and DOWN not in up_line, f"涨的颜色错了: {up_line}"
    assert DOWN in down_line and UP not in down_line, f"跌的颜色错了: {down_line}"


def test_top_truncates_rows():
    """top=1 只渲染 1 行数据。"""
    html = build_html(_df(), top=1)
    assert html.count("<tr><td>") == 1
