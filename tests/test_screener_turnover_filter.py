# -*- coding: utf-8 -*-
"""M25-B 守卫：智能选股的「剔除高换手 Top20%」。

🔴 证伪力映射
--------------
* 把 ``high_turnover_mask`` 改成「升序取前 frac」（剔除低换手）→ 用例 1 红。
* 把 ``frac<=0`` 的短路删掉 → 用例 2 红（默认行为被改）。
* 把 NaN 也当高换手剔除 → 用例 3 红。
* 把分位改成基于**已筛选子集**（而不是输入全集）→ 用例 5 红。
* 去掉 ``smart_screen`` 里的 ``exclude_high_turnover`` 接线 → 用例 4/5 红。
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from data.screener import high_turnover_mask, smart_screen  # noqa: E402


def _df(n: int = 100, price: float = 10.0) -> pd.DataFrame:
    """turnover_rate = 1..n，其余字段给足 smart_screen 需要的列。"""
    return pd.DataFrame({
        "code": [f"{600000 + i:06d}" for i in range(n)],
        "name": [f"股票{i}" for i in range(n)],
        "price": [price] * n,
        "pct_change": [0.0] * n,
        "volume": [1e6] * n,
        "turnover": [1e8] * n,
        "turnover_rate": list(range(1, n + 1)),
        "pe": [10.0] * n,
        "pb": [1.0] * n,
        "market_cap": [1e10] * n,
        "main_capital": [0.0] * n,
        "net_flow_pct": [0.0] * n,
        "industry": ["银行"] * n,
    })


def test_mask_excludes_top_frac():
    """🔴 承重：剔除的是**换手率最高**的 20%，不是最低的。"""
    df = _df(100)
    mask = high_turnover_mask(df, 0.20)

    assert int(mask.sum()) == 20, f"应剔除 20 只，实际 {int(mask.sum())}"
    kept = df.loc[~mask.to_numpy(), "turnover_rate"]
    dropped = df.loc[mask.to_numpy(), "turnover_rate"]
    assert kept.max() < dropped.min(), f"剔除的不是最高组：kept.max={kept.max()} dropped.min={dropped.min()}"
    assert kept.max() == 80


def test_mask_zero_frac_is_noop():
    """frac<=0 / None → 全 False（默认行为必须与改造前逐位一致）。"""
    df = _df(100)
    for frac in (0, 0.0, None, -0.1):
        mask = high_turnover_mask(df, frac)
        assert not mask.any(), f"frac={frac} 竟然剔除了股票"


def test_mask_keeps_nan_turnover():
    """换手率缺失 ≠ 高换手：NaN 一律保留；``frac`` 按**有效样本**计算。

    用 120 行（10 只 NaN → 有效 110 ≥ 守卫阈值 100），避免踩到「小样本不判定」分支。
    """
    df = _df(120)
    df.loc[:9, "turnover_rate"] = np.nan          # 10 只缺失 → 有效 110 只
    mask = high_turnover_mask(df, 0.20)

    assert not mask.iloc[:10].any(), "NaN 行被误剔"
    # 有效 110 只的 20% = 22 只（不是 24）——frac 相对有效样本，不是相对总行数
    assert int(mask.sum()) == 22, f"应剔 22 只（110×20%），实际 {int(mask.sum())}"


def test_mask_small_sample_noop():
    """有效样本 < 100 → 不判定（避免小池子被砍光）。"""
    df = _df(40)
    assert not high_turnover_mask(df, 0.20).any()


def test_smart_screen_wires_exclusion():
    """smart_screen 必须真的把开关接上（关 → 100 只；开 → 80 只）。"""
    df = _df(100)
    assert len(smart_screen(df)) == 100
    out = smart_screen(df, exclude_high_turnover=0.20)
    assert len(out) == 80, f"剔除后应剩 80 只，实际 {len(out)}"
    assert out["turnover_rate"].max() == 80


def test_quantile_uses_full_universe_not_filtered_subset():
    """🔴 承重用例：分位基于**输入全集**，不是「已筛选子集」。

    构造：turnover 1..100；其中 91..100 这 10 只价格=1，会被 price>=5 过滤掉。
    * 正确（全集分位）：cutoff=80.1 → 剔除 81..100 → 再过价格过滤 → 剩 **80** 只。
    * 错误（子集分位）：价格过滤后剩 1..90，其 top20% = 73..90 → 剩 **72** 只。
    """
    df = _df(100)
    df.loc[90:, "price"] = 1.0        # turnover 91..100 是低价股

    out = smart_screen(df, price_min=5.0, exclude_high_turnover=0.20)

    assert len(out) == 80, (
        f"应剩 80 只（全集分位口径），实际 {len(out)}；"
        f"若为 72 则说明用了「筛选后子集」的分位")
    assert out["turnover_rate"].max() == 80
