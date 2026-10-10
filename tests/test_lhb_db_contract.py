"""``get_lhb_daily`` 输出列契约 —— 防回退守卫（**双路、零网络、零生产库**）。

背景（真实故障，2026-10-10）
--------------------------
``tabs/tab9_lhb.py:117`` 抛 ``KeyError: 'code'``。根因 =
``data.lhb.get_lhb_daily()`` 两条分支列名契约不一致：

* **DB 分支**：``get_lhb_daily_db()``（``data/database.py:2604``，``SELECT * FROM lhb_daily``）
  返回**物理列名** ``symbol`` / ``trade_date``，**无 ``code``**。
* **API 分支**：``_fetch_lhb_daily_sina`` 起产出**业务列名** ``code`` / ``date``，**无 ``symbol``**。

缺陷长期被掩盖：``lhb_daily`` 在 ``2d067de`` 之前恒 0 行，DB 分支从未被走到；表被写上之后
DB 分支第一次命中即崩。

修复：``_LHB_DB_RENAME`` + ``_LHB_OUTPUT_COLUMNS`` + ``_normalize_lhb_db_rows``，
使「无论数据来自 DB 还是 API，``get_lhb_daily`` 的输出列集合逐字相同」。

🔴 本文件的证伪力（把下列实现回退，对应断言必变红 —— 请勿删除这些用例）
------------------------------------------------------------------------
* 把 DB 分支 ``return _normalize_lhb_db_rows(cached)`` 改回 ``return cached``
  → 物理列 ``symbol`` / ``trade_date`` 直接外泄，且 ``code`` 缺失
  → ``test_output_contract[db]`` / ``test_two_routes_have_identical_column_set`` 变红，
   ``test_db_path_preserves_values`` 抛 ``KeyError: 'code'``（与线上崩溃同指纹）。
* 把 ``_LHB_DB_RENAME`` 改成空 dict → DB 分支 ``code`` 恒为 NA
  → ``test_db_path_preserves_values`` 变红（``code`` 顺序不符）。
* 去掉 ``_normalize_lhb_db_rows`` 里对 ``_LHB_OUTPUT_COLUMNS`` 的缺列补 NA 循环
  → 源缺 ``volume`` 时 ``out[_LHB_OUTPUT_COLUMNS]`` 抛 ``KeyError: 'volume'`` → 变红。

两条路径都**不联网、不连生产库**：DB 分支 monkeypatch ``get_lhb_daily_db`` 返回合成
物理列名 frame；API 分支 monkeypatch 三个 ``_fetch_*_sina``；两条路径都把
``insert_lhb_daily`` 换成 no-op，确保绝不写库。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import data.database as dbmod  # noqa: E402
import data.lhb as lhb  # noqa: E402

_DATE = "20261009"

# ``lhb_daily`` 的 DDL 物理列（data/database.py:491-510）。
# 🔴 故意**不含 ``volume``**：表里确实没有这一列，正是要验「缺列补 NA」。
_DB_PHYSICAL_COLUMNS = [
    "symbol", "trade_date", "name", "close", "pct_change", "turnover",
    "net_buy", "inst_buy", "inst_sell", "accum_buy", "accum_sell",
    "buy_seat_count", "sell_seat_count", "onboard_days", "reason",
]

# 喂入的物理 symbol 顺序 —— 断言 4 要求输出 ``code`` 与它逐一相等。
_SYMBOLS = ["600000", "000001", "300750"]

# tab9_lhb.py 实际读取的业务列（:71 用 code/name；:79-88 用 close/pct_change/
# turnover/net_buy/inst_buy/inst_sell/accum_buy/accum_sell）。任一缺失即 UI 崩。
_UI_READ_COLUMNS = {
    "code", "name", "close", "pct_change", "turnover",
    "net_buy", "inst_buy", "inst_sell", "accum_buy", "accum_sell",
}


def _make_db_frame(symbols):
    """构造 ``get_lhb_daily_db`` 的原始返回：物理列名 + lhb_daily DDL（**无 volume**）。"""
    frame = pd.DataFrame({
        "symbol": list(symbols),
        "trade_date": ["2026-10-09"] * len(symbols),   # DATE 形态，验归一为 'YYYYMMDD'
        "name": [f"name_{s}" for s in symbols],
        "close": [10.0] * len(symbols),
        "pct_change": [1.5] * len(symbols),
        "turnover": [100.0] * len(symbols),
        "net_buy": [1.0] * len(symbols),
        "inst_buy": [2.0] * len(symbols),
        "inst_sell": [3.0] * len(symbols),
        "accum_buy": [4.0] * len(symbols),
        "accum_sell": [5.0] * len(symbols),
        "buy_seat_count": [1] * len(symbols),
        "sell_seat_count": [2] * len(symbols),
        "onboard_days": [1] * len(symbols),
        "reason": ["r"] * len(symbols),
    })
    assert list(frame.columns) == _DB_PHYSICAL_COLUMNS, "合成 frame 必须照抄 lhb_daily DDL"
    return frame


def _make_api_daily(symbols):
    """``_fetch_lhb_daily_sina`` 产出（业务列名，**无 symbol**）。"""
    return pd.DataFrame({
        "code": list(symbols),
        "name": [f"name_{s}" for s in symbols],
        "close": [10.0] * len(symbols),
        "pct_change": [1.5] * len(symbols),
        "volume": [1.0] * len(symbols),
        "turnover": [100.0] * len(symbols),
        "reason": ["r"] * len(symbols),
    })


def _make_api_ggtj(symbols):
    """``_fetch_lhb_ggtj_sina`` 产出。"""
    return pd.DataFrame({
        "code": list(symbols),
        "onboard_days": [1] * len(symbols),
        "accum_buy": [4.0] * len(symbols),
        "accum_sell": [5.0] * len(symbols),
        "net_buy": [1.0] * len(symbols),
        "buy_seat_count": [1] * len(symbols),
        "sell_seat_count": [2] * len(symbols),
    })


def _make_api_jgmx(symbols):
    """``_fetch_lhb_jgmx_sina`` 产出（该函数内部会丢弃 date 列，故这里直接给终态）。"""
    return pd.DataFrame({
        "code": list(symbols),
        "inst_buy": [2.0] * len(symbols),
        "inst_sell": [3.0] * len(symbols),
    })


def _run_route(monkeypatch, route):
    """跑「有 DB」或「空 DB」两条路径，零网络、零写库，返回 ``get_lhb_daily`` 输出。"""
    monkeypatch.setattr(dbmod, "insert_lhb_daily", lambda df: len(df))   # 绝不写库
    if route == "db":
        monkeypatch.setattr(
            dbmod, "get_lhb_daily_db",
            lambda trade_date=None: _make_db_frame(_SYMBOLS),
        )
    else:
        monkeypatch.setattr(
            dbmod, "get_lhb_daily_db",
            lambda trade_date=None: pd.DataFrame(),                     # 空 DB → 走 API
        )
        monkeypatch.setattr(
            lhb, "_fetch_lhb_daily_sina",
            lambda date: _make_api_daily(_SYMBOLS),
        )
        monkeypatch.setattr(
            lhb, "_fetch_lhb_ggtj_sina",
            lambda symbol="5": _make_api_ggtj(_SYMBOLS),
        )
        monkeypatch.setattr(
            lhb, "_fetch_lhb_jgmx_sina",
            lambda: _make_api_jgmx(_SYMBOLS),
        )
    return lhb.get_lhb_daily(date=_DATE)


# ═══════════════ 断言 1-3：双路列契约（表驱动） ═══════════════

@pytest.mark.parametrize("route", ["db", "api"])
def test_output_contract(monkeypatch, route):
    """单路：列集合逐字等于 ``_LHB_OUTPUT_COLUMNS``；无物理列外泄；UI 读取列齐全。

    证伪点：DB 分支回退成 ``return cached`` → 该路多出 ``symbol``/``trade_date`` 且缺
    ``code``/``date`` → (1) 列集合偏离、(2) 物理列外泄 → 红。
    """
    out = _run_route(monkeypatch, route)
    cols = set(out.columns)
    contract = set(lhb._LHB_OUTPUT_COLUMNS)

    # (1) 本路输出列集合 == 契约
    assert cols == contract, (
        f"[{route}] 输出列集合偏离契约：多={sorted(cols - contract)} 缺={sorted(contract - cols)}"
    )
    # (2) 物理列名不得外泄
    assert "symbol" not in cols, f"[{route}] 物理列 symbol 外泄：{sorted(cols)}"
    assert "trade_date" not in cols, f"[{route}] 物理列 trade_date 外泄：{sorted(cols)}"
    # (3) UI 实际读取的列必须全在（tab9_lhb.py:117 崩溃的直接判据）
    missing = _UI_READ_COLUMNS - cols
    assert not missing, f"[{route}] UI 读取列缺失（tab9 会 KeyError）：{sorted(missing)}"


def test_two_routes_have_identical_column_set(monkeypatch):
    """跨路：空 DB 路径 == 有 DB 路径 == ``set(_LHB_OUTPUT_COLUMNS)``（逐字相等）。

    这是本守卫的**核心不变量**：两条分支列契约必须完全一致。
    证伪点：DB 分支回退成 ``return cached`` → 有 DB 路多出 symbol/trade_date、缺
    code/date → 三方不再相等 → 红。
    """
    db_cols = set(_run_route(monkeypatch, "db").columns)
    api_cols = set(_run_route(monkeypatch, "api").columns)
    contract = set(lhb._LHB_OUTPUT_COLUMNS)

    assert db_cols == api_cols, f"两路列集合不一致：DB={sorted(db_cols)} API={sorted(api_cols)}"
    assert db_cols == contract, f"有 DB 路偏离契约：{sorted(db_cols ^ contract)}"


# ═══════════════ 断言 4：值不被改坏（有 DB 路径） ═══════════════

def test_db_path_preserves_values(monkeypatch):
    """有 DB 路径：``code`` 顺序与喂入的 symbol 逐一相等；``date`` 归一为 '20261009'。

    证伪点：
    * ``_LHB_DB_RENAME`` 改空 dict → ``code`` 恒 NA → 顺序断言红；
    * 去掉 ``date`` 的 ``to_datetime(...).strftime('%Y%m%d')`` 归一 → 值/类型不符 → 红；
    * 去掉缺列补 NA 循环 → 缺 ``volume`` 时 ``KeyError: 'volume'`` → 红。
    """
    monkeypatch.setattr(
        dbmod, "get_lhb_daily_db",
        lambda trade_date=None: _make_db_frame(_SYMBOLS),
    )
    monkeypatch.setattr(dbmod, "insert_lhb_daily", lambda df: len(df))

    out = lhb.get_lhb_daily(date=_DATE)

    assert out["code"].tolist() == _SYMBOLS, (
        f"code 取值/顺序被改坏：{out['code'].tolist()} != {_SYMBOLS}"
    )
    assert out["date"].iloc[0] == "20261009", (
        f"date 未归一为 'YYYYMMDD'：{out['date'].iloc[0]!r}"
    )
    # lhb_daily 表没有 volume 列 → 必须补 pd.NA（而非缺列 / KeyError）
    assert "volume" in out.columns and out["volume"].isna().all(), "缺列 volume 未补 NA"


if __name__ == "__main__":       # pragma: no cover - 手动自检入口
    print("运行: pytest -k lhb_db_contract")
