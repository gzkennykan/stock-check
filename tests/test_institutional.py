"""机构行为评分（A1'）守卫。

🔴 证伪力
* 分档改了/顺序错 → ``test_bands`` 红。
* 把 lhb 金额当「元」而没乘 1e4 → ``test_unit_wan_not_yuan`` 红
  （2026-12-01 原型第一版就栽在这：17.8 亿的机构净买被判成 0 分）。
* 纯游资（上榜但机构净额=0）被给正分 → ``test_retail_is_negative`` 红。
* 无上榜记录被扣分 → ``test_no_event_is_zero`` 红。
"""
from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from data.institutional import score_from_lhb


def test_no_event_is_zero():
    """没有龙虎榜记录 → 0 分、kind=none（UI 显示「—」，不扣分）。"""
    assert score_from_lhb(0.0, 0) == (0, "none")
    assert score_from_lhb(1e9, 0) == (0, "none")


def test_bands():
    """机构净买分档：>1亿5 / >5000万4 / >2000万3 / >500万2 / >0 1。"""
    assert score_from_lhb(1.5e8, 1) == (5, "buy")
    assert score_from_lhb(1.0e8, 1) == (4, "buy")     # 恰好 1 亿 → 不满足 “>”
    assert score_from_lhb(6e7, 1) == (4, "buy")
    assert score_from_lhb(2.5e7, 1) == (3, "buy")
    assert score_from_lhb(1e7, 1) == (2, "buy")
    assert score_from_lhb(1e6, 1) == (1, "buy")


def test_negative_bands():
    """机构净卖：> -5000万 → -1；< -5000万 → -3。"""
    assert score_from_lhb(-1e7, 2) == (-1, "sell")
    assert score_from_lhb(-5e7, 2) == (-1, "sell")    # 恰好 -5000 万 → 不满足 “<”
    assert score_from_lhb(-8e7, 2) == (-3, "sell")


def test_retail_is_negative():
    """上榜但机构净额恰为 0 = 纯游资 → -1（与“剔除上榜股”的既有结论一致）。"""
    assert score_from_lhb(0.0, 3) == (-1, "retail")


def test_unit_wan_not_yuan():
    """回归：lhb 金额单位是**万元**。

    178193（万元）= 17.8 亿 → 必须拿满分 5；若有人误当“元”直接传入，
    该值只有 17.8 万，会被判成 +1 —— 这是一个真实踩过的坑。
    """
    assert score_from_lhb(178193 * 10000.0, 2) == (5, "buy")
    assert score_from_lhb(178193.0, 2) == (1, "buy")   # 未换算的反例


def test_composite_reworks_correctly():
    """综合分：基础分（三项满分=100）+ 机构有向分，且夹在 0-100。

    旧实现把机构行为当 10% 权重，无事件等于白扔 10 分；
    新实现无事件时基础分就已是满分，有事件才加/减。
    """
    from data.institutional import composite_score

    # 三项全满 + 无事件 → 100（不再被“机构=0”拉低到 90）
    assert composite_score(70, 40, 28, 0) == 100.0
    # 三项全零 + 机构 -3 → 夹到 0，不出现负分
    assert composite_score(0, 0, 0, -3) == 0.0
    # 满分 + 机构 +5 → 夹到 100
    assert composite_score(70, 40, 28, 5) == 100.0
    # 基础 60 分附近：三项各一半 → base=50；+5 → 55；-3 → 47
    assert composite_score(35, 20, 14, 0) == 50.0
    assert composite_score(35, 20, 14, 5) == 55.0
    assert composite_score(35, 20, 14, -3) == 47.0
