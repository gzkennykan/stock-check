"""北向 ``DEAL_AMT`` 单位换算守卫 —— 防「低估 100×」回归（纯 monkeypatch，不联网、不写库）。

被修的缺陷
----------
``data/northbound.py`` 早期把东财 ``DEAL_AMT`` 当成**万元**处理（``/ 10000``），
但它实际是**百万元**（10^6 元）→ 换算成**亿元**应 ``/ 100``。
后果：``northbound_flow.total_buy`` 全表 2,765 行 + ``fetch_northbound_flow()`` 返回的
``deal_amt`` **低估 100×**，而 ``tabs/tab12_northbound.py`` 的图表标题写着「（亿元）」
→ UI 一直显示小 100 倍的数字（2026-10-09 真机验收发现，已随本守卫修复）。

真机证据（写死在下方锚点用例里）
--------------------------------
① ``MUTUAL_TYPE="005"`` 的 ``DEAL_AMT`` == ``001``(沪股通) + ``003``(深股通) → 通道选对了；
② 2014-11-17（沪股通开通首日）``DEAL_AMT=12082`` → 120.82 亿元，与公开成交额 ≈120.8 亿吻合；
③ 库内交叉验证：北向 / 全市场成交额占比 ×1 = 0.12~0.16%（不可能），
   ×100 = 11.5~15.7%（跨 2021/2024/2026 稳定，正合历史 10~15%）。

🔴 证伪力映射（把下列实现改坏，对应断言必变红 —— 请勿删除这些用例）
--------------------------------------------------------------------
* ``/ _DEAL_AMT_PER_YI`` 改回 ``/ 10000``（或任何 100× 偏差）
    → ``test_fetch_converts_deal_amt_to_yi`` / ``test_written_total_buy_matches_returned_deal_amt`` 变红。
* 常量 ``_DEAL_AMT_PER_YI`` 由 ``100.0`` 改成别的值
    → ``test_deal_amt_divisor_is_one_hundred`` 变红。
* 常量不再被换算式引用（例如把 ``/ _DEAL_AMT_PER_YI`` 换成字面量）
    → ``test_conversion_actually_uses_the_constant`` 变红（把常量改成 10000 后输出不变即证明没接线）。
* 干脆不做换算（去掉除法）
    → ``test_fetch_converts_deal_amt_to_yi`` 变红（量级差 10^8）。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import data.northbound as nb

# 两个真机锚点：(TRADE_DATE, 上游 DEAL_AMT, 期望的 亿元)
_ANCHOR_FIRST_DAY = ("2014-11-17", 12082.0, 120.82)        # 沪股通开通首日 ≈120.8 亿
_ANCHOR_RECENT = ("2026-10-09", 296735.35, 2967.3535)       # 真机实测 DEAL_AMT


class _Resp:
    """伪造 requests 响应（只用到 ``.json()``）。"""

    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


def _api_payload(rows) -> dict:
    """``rows`` = [(TRADE_DATE, DEAL_AMT), ...]，单页响应。"""
    return {
        "success": True,
        "result": {
            "data": [{"TRADE_DATE": f"{d} 00:00:00", "DEAL_AMT": amt} for d, amt in rows],
            "pages": 1,
        },
    }


def _patch_api(monkeypatch, rows, captured: list):
    """把 DB 变空迫使走 API，并把写库调用捕获到 ``captured``。"""
    monkeypatch.setattr("data.database.get_northbound_flow_db",
                        lambda n_days=2000: pd.DataFrame())
    monkeypatch.setattr(nb, "resilient_session", lambda: object())
    monkeypatch.setattr(nb, "resilient_get",
                        lambda *a, **k: _Resp(_api_payload(rows)))
    monkeypatch.setattr("data.database.insert_northbound_flow",
                        lambda df: captured.append(df) or len(df))


# ───────────────────────── 1. 常量本身就是契约 ─────────────────────────

def test_deal_amt_divisor_is_one_hundred():
    """``DEAL_AMT`` 单位为百万元 → 亿元必须除以 **100**（不是 10000）。"""
    assert nb._DEAL_AMT_PER_YI == pytest.approx(100.0), (
        "DEAL_AMT→亿元 的换算系数被改动；若非 100，total_buy/deal_amt 会整体错倍数"
    )
    assert nb._DEAL_AMT_PER_YI != 10000.0, "回归到「误当万元」的旧缺陷"


# ───────────────────────── 2. 返回值口径（真机锚点） ─────────────────────────

def test_fetch_converts_deal_amt_to_yi(monkeypatch):
    """两个真机锚点的换算值必须精确等于 亿元 口径（旧除以 10000 会小 100 倍）。"""
    captured: list = []
    _patch_api(monkeypatch, [(d, a) for d, a, _ in (_ANCHOR_FIRST_DAY, _ANCHOR_RECENT)], captured)

    out = nb.fetch_northbound_flow()

    got = {pd.Timestamp(d).normalize(): v for d, v in out["deal_amt"].items()}
    for d, amt, expect_yi in (_ANCHOR_FIRST_DAY, _ANCHOR_RECENT):
        key = pd.Timestamp(d).normalize()
        assert key in got, f"锚点 {d} 未出现在返回值里"
        assert got[key] == pytest.approx(expect_yi, rel=1e-9), (
            f"{d}: DEAL_AMT={amt} 应换算为 {expect_yi} 亿元，实得 {got[key]}"
        )
        # 显式反向断言：旧缺陷值（/10000）必须**不**出现
        assert got[key] != pytest.approx(amt / 10000.0, rel=1e-9), (
            f"{d} 又回到了 /10000 的旧口径（低估 100×）"
        )


def test_magnitude_is_plausible_northbound_turnover(monkeypatch):
    """量级合理性：北向单日成交额应在百亿以上（旧口径会掉到几十亿）。"""
    captured: list = []
    _patch_api(monkeypatch, [(d, a) for d, a, _ in (_ANCHOR_FIRST_DAY, _ANCHOR_RECENT)], captured)
    out = nb.fetch_northbound_flow()
    assert float(out["deal_amt"].min()) > 100.0, (
        "北向单日成交额跌破 100 亿元 —— 口径可能又被缩小了 100 倍"
    )


# ───────────────────────── 3. 写库口径与返回值一致 ─────────────────────────

def test_written_total_buy_matches_returned_deal_amt(monkeypatch):
    """落库的 ``total_buy`` 必须与返回的 ``deal_amt`` 同口径（否则 UI 与库两套数）。"""
    captured: list = []
    _patch_api(monkeypatch, [_ANCHOR_RECENT[:2]], captured)

    out = nb.fetch_northbound_flow()

    assert captured, "API 拉到数据后未写库"
    written = captured[0]
    assert "total_buy" in written.columns
    assert float(written["total_buy"].iloc[0]) == pytest.approx(_ANCHOR_RECENT[2], rel=1e-9)
    assert float(out["deal_amt"].iloc[0]) == pytest.approx(_ANCHOR_RECENT[2], rel=1e-9)


def test_table_column_set_is_unchanged(monkeypatch):
    """换算改动**不得**顺带改变写入列集合（避免 BinderException）。"""
    captured: list = []
    _patch_api(monkeypatch, [_ANCHOR_RECENT[:2]], captured)
    nb.fetch_northbound_flow()
    assert set(captured[0].columns) == {
        "trade_date", "total_buy", "total_sell", "net_flow",
        "sh_buy", "sh_sell", "sz_buy", "sz_sell",
    }


# ───────────────────────── 4. 常量确实被换算式引用（功能性接线守卫） ─────────────────────────

def test_conversion_actually_uses_the_constant(monkeypatch):
    """把常量改成 10000 → 输出必须相应缩小 100 倍；若不变，说明换算式用了字面量（未接线）。"""
    captured: list = []
    _patch_api(monkeypatch, [_ANCHOR_RECENT[:2]], captured)
    baseline = float(nb.fetch_northbound_flow()["deal_amt"].iloc[0])

    monkeypatch.setattr(nb, "_DEAL_AMT_PER_YI", 10000.0)
    captured2: list = []
    _patch_api(monkeypatch, [_ANCHOR_RECENT[:2]], captured2)
    mutated = float(nb.fetch_northbound_flow()["deal_amt"].iloc[0])

    assert mutated == pytest.approx(baseline / 100.0, rel=1e-9), (
        "改常量后输出没变 —— 换算式没有引用 _DEAL_AMT_PER_YI（守卫已失效）"
    )
