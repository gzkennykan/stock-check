"""北向资金刷新自愈 —— 防「自锁陈旧」守卫（纯 monkeypatch，**不联网、不写生产库**）。

两处被修的自锁缺陷（见交付报告）：
* **Bug A** ``fetch_northbound_flow`` 的 DB 优先分支原先「非空即 return」→ 库里有
  2725 行就把 API 分支锁成死代码，永远拿不到比 2026-08-06 更新的数据。
* **Bug B** ``fetch_northbound_summary`` 的写库守卫用英文字面列名
  （``"date" in df.columns or "trade_date" in df.columns``）碰运气，而 akshare 汇总返回
  **中文列名** → 守卫恒假 → 即使拉到最新数据也永远不落库。

🔴 证伪力映射（把下列实现改坏，对应断言必变红 —— 请勿删除这些用例）
--------------------------------------------------------------------------------
* ``fetch_northbound_flow`` 的 DB 判据改回「非空即 return」（去掉新鲜度检查）
    → ``test_db_stale_falls_through_to_api`` 变红（API 不再被调用、返回的仍是旧 DB）。
* 去掉 ``force_refresh`` 短路（DB 最新时仍直接返回缓存）
    → ``test_force_refresh_bypasses_db`` 变红。
* DB 已最新时仍去拉 API（去掉短路返回）
    → ``test_db_fresh_short_circuits`` 变红（白耗网络）。
* 新鲜度判据挪到 ``start_date``/``end_date`` 切片**之后**算
    → ``test_freshness_judged_before_range_slicing`` 变红（传入区间会改变判据语义）。
* 汇总写库守卫改回 ``"date" in df.columns or "trade_date" in df.columns``
    → ``test_summary_writes_with_chinese_columns`` 变红（中文列 df 不再触发写库）。
* 汇总映射改回**按位置/序号**取列，而非按列名
    → ``test_summary_mapping_uses_only_table_columns`` 变红（列名集合不再等于表列）。
* 缺必需列（``交易日``）时不再响亮失败、静默写库
    → ``test_summary_missing_required_column_fails_loudly`` 变红。
* 北向净买额全为 0/空时仍写库（用 0 占位）
    → ``test_summary_all_zero_net_skips_write`` 变红。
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

# ``northbound_flow`` 表除 ``updated_at`` 外的业务列（insert SQL 会 SELECT 全部 8 列）。
_TABLE_COLUMNS = {
    "trade_date", "total_buy", "total_sell", "net_flow",
    "sh_buy", "sh_sell", "sz_buy", "sz_sell",
}


# ───────────────────────────── 测试桩 ─────────────────────────────

def _db_flow_df(dates, total_buy: float = 1.0) -> pd.DataFrame:
    """伪造 ``get_northbound_flow_db()`` 的返回（列名与生产库一致）。"""
    dates = list(dates)
    return pd.DataFrame({
        "trade_date": pd.to_datetime(dates),
        "total_buy": [total_buy] * len(dates),
        "total_sell": None, "net_flow": None,
        "sh_buy": None, "sh_sell": None, "sz_buy": None, "sz_sell": None,
    })


class _Resp:
    """伪造 requests 响应（只用到 ``.json()``）。"""

    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


def _api_payload(dates, deal_amt: float = 326217.55) -> dict:
    """伪造东财 datacenter-web 单页响应（TRADE_DATE + DEAL_AMT）。"""
    return {
        "success": True,
        "result": {
            "data": [{"TRADE_DATE": f"{d} 00:00:00", "DEAL_AMT": deal_amt} for d in dates],
            "pages": 1,
        },
    }


def _summary_df(net_hs: float, net_sz: float, day: str = "2026-10-09") -> pd.DataFrame:
    """真实 13 个中文列名的 akshare 汇总 df（北向两行 + 南向两行）。"""
    return pd.DataFrame([
        {"交易日": day, "类型": "沪港通", "板块": "沪股通", "资金方向": "北向",
         "交易状态": 3, "成交净买额": net_hs, "资金净流入": 0.0, "当日资金余额": 0.0,
         "上涨数": 960, "持平数": 31, "下跌数": 653,
         "相关指数": "上证指数", "指数涨跌幅": 0.05},
        {"交易日": day, "类型": "深港通", "板块": "深股通", "资金方向": "北向",
         "交易状态": 3, "成交净买额": net_sz, "资金净流入": 0.0, "当日资金余额": 0.0,
         "上涨数": 1148, "持平数": 32, "下跌数": 706,
         "相关指数": "深证成指", "指数涨跌幅": 0.17},
        {"交易日": day, "类型": "沪港通", "板块": "港股通(沪)", "资金方向": "南向",
         "交易状态": 3, "成交净买额": -23.308641, "资金净流入": 420.0, "当日资金余额": 0.0,
         "上涨数": 447, "持平数": 28, "下跌数": 192,
         "相关指数": "恒生指数", "指数涨跌幅": 1.79},
        {"交易日": day, "类型": "深港通", "板块": "港股通(深)", "资金方向": "南向",
         "交易状态": 3, "成交净买额": 26.215364, "资金净流入": 420.0, "当日资金余额": 0.0,
         "上涨数": 447, "持平数": 28, "下跌数": 192,
         "相关指数": "恒生指数", "指数涨跌幅": 1.79},
    ])


# ══════════════════════════ Bug A：DB 陈旧 → 让路 API ══════════════════════════

def test_db_stale_falls_through_to_api(monkeypatch):
    """承重：DB 非空但 max 日期落后于库内最新交易日 → **必须**走到 API。"""
    stale = _db_flow_df(["2026-08-05", "2026-08-06"])
    monkeypatch.setattr("data.database.get_northbound_flow_db", lambda n_days=200: stale)
    monkeypatch.setattr("data.database.get_latest_trading_date", lambda: "2026-10-09")

    calls = {"api": 0, "inserted": []}

    def fake_get(*args, **kwargs):
        calls["api"] += 1
        return _Resp(_api_payload(["2026-10-08", "2026-10-09"]))

    monkeypatch.setattr(nb, "resilient_get", fake_get)
    monkeypatch.setattr(nb, "resilient_session", lambda: object())
    monkeypatch.setattr("data.database.insert_northbound_flow",
                        lambda df: calls["inserted"].append(df))

    out = nb.fetch_northbound_flow()

    assert calls["api"] >= 1, "DB 陈旧时未走到 API —— 「非空即 return」的自锁陈旧回归"
    assert out.index.max() == pd.Timestamp("2026-10-09"), "返回值未采用 API 的最新数据"
    assert calls["inserted"], "API 拉到的数据未写库"


def test_db_fresh_short_circuits(monkeypatch):
    """DB 已是最新 → 不调 API，直接返回 DB（保证不白拉网络）。"""
    fresh = _db_flow_df(["2026-10-08", "2026-10-09"])
    monkeypatch.setattr("data.database.get_northbound_flow_db", lambda n_days=200: fresh)
    monkeypatch.setattr("data.database.get_latest_trading_date", lambda: "2026-10-09")

    def boom(*args, **kwargs):
        raise AssertionError("DB 已最新却仍去拉 API（白耗网络）")

    monkeypatch.setattr(nb, "resilient_get", boom)
    monkeypatch.setattr(nb, "resilient_session", lambda: object())
    written = []
    monkeypatch.setattr("data.database.insert_northbound_flow",
                        lambda df: written.append(df))

    out = nb.fetch_northbound_flow()

    assert out.index.max() == pd.Timestamp("2026-10-09")
    assert "deal_amt" in out.columns              # total_buy 回填为 deal_amt
    assert written == [], "DB 已最新却仍写库"


def test_force_refresh_bypasses_db(monkeypatch):
    """``force_refresh=True`` → 即使 DB 最新也走 API。"""
    fresh = _db_flow_df(["2026-10-09"])
    monkeypatch.setattr("data.database.get_northbound_flow_db", lambda n_days=200: fresh)
    monkeypatch.setattr("data.database.get_latest_trading_date", lambda: "2026-10-09")

    calls = {"api": 0}

    def fake_get(*args, **kwargs):
        calls["api"] += 1
        return _Resp(_api_payload(["2026-10-09"]))

    monkeypatch.setattr(nb, "resilient_get", fake_get)
    monkeypatch.setattr(nb, "resilient_session", lambda: object())
    monkeypatch.setattr("data.database.insert_northbound_flow", lambda df: 0)

    nb.fetch_northbound_flow(force_refresh=True)

    assert calls["api"] == 1, "force_refresh 未绕过 DB 缓存"


def test_freshness_judged_before_range_slicing(monkeypatch):
    """新鲜度判据必须在 ``start_date``/``end_date`` 切片**之前**算。

    给一个「DB 落后最新交易日、但调用方传入的窄区间内看似完整」的场景：
    若判据挪到切片之后，窄区间会把 db_max 抬到区间上界 → 误判「新鲜」而不走 API。
    """
    stale = _db_flow_df(["2026-08-05", "2026-08-06"])
    monkeypatch.setattr("data.database.get_northbound_flow_db", lambda n_days=200: stale)
    monkeypatch.setattr("data.database.get_latest_trading_date", lambda: "2026-10-09")
    calls = {"api": 0}

    def fake_get(*args, **kwargs):
        calls["api"] += 1
        return _Resp(_api_payload(["2026-10-09"]))

    monkeypatch.setattr(nb, "resilient_get", fake_get)
    monkeypatch.setattr(nb, "resilient_session", lambda: object())
    monkeypatch.setattr("data.database.insert_northbound_flow", lambda df: 0)

    # 传入窄区间（完全落在旧 DB 覆盖内）—— 判据若在切片后算会被区间蒙蔽
    nb.fetch_northbound_flow("2026-08-01", "2026-08-06")

    assert calls["api"] == 1, "新鲜度判据疑似被 start_date/end_date 切片改变语义"


# ══════════════════════════ Bug B：按列名映射写库 ══════════════════════════

def test_summary_writes_with_chinese_columns(monkeypatch):
    """喂中文列名的汇总 df（北向净额非零）→ ``insert_northbound_flow`` 必须被调用，
    且传入 df 的列名全部落在 ``northbound_flow`` 表列内。"""
    monkeypatch.setattr("data.database.get_northbound_flow_db",
                        lambda n_days=1: pd.DataFrame())
    monkeypatch.setattr("akshare.stock_hsgt_fund_flow_summary_em",
                        lambda: _summary_df(12.3, 5.6))
    written = []
    monkeypatch.setattr("data.database.insert_northbound_flow",
                        lambda df: written.append(df))

    out = nb.fetch_northbound_summary()

    assert not out.empty, "汇总内容不该被写库逻辑吞掉（返回值须原样返回）"
    assert written, ("中文列名汇总未触发写库 —— 守卫靠英文字面列名碰运气的回归")
    cols = set(written[0].columns)
    assert cols <= _TABLE_COLUMNS, f"写入了非表列：{cols - _TABLE_COLUMNS}"
    assert cols == _TABLE_COLUMNS, "insert SQL 需全部 8 个业务列，缺列会 BinderException"
    # 沪股通 + 深股通按日聚合成一行
    assert len(written[0]) == 1
    assert written[0].iloc[0]["net_flow"] == pytest.approx(12.3 + 5.6)


def test_summary_mapping_uses_only_table_columns():
    """映射函数只产出表内业务列（**按列名**），南向港股通被排除。"""
    rows = nb._summary_rows_for_db(_summary_df(12.3, 5.6))

    assert list(rows.columns) == list(nb._DB_FLOW_COLUMNS)
    assert set(rows.columns) <= _TABLE_COLUMNS
    assert len(rows) == 1                                   # 一天一行
    assert pd.Timestamp(rows.iloc[0]["trade_date"]) == pd.Timestamp("2026-10-09")
    # 只累加北向两行（沪股通 12.3 + 深股通 5.6），不含南向 -23.3 / 26.2
    assert rows.iloc[0]["net_flow"] == pytest.approx(12.3 + 5.6)


def test_summary_missing_required_column_fails_loudly(monkeypatch, capsys):
    """缺必需列（``交易日``）→ 响亮失败（打印可见原因）且**不写库**。"""
    monkeypatch.setattr("data.database.get_northbound_flow_db",
                        lambda n_days=1: pd.DataFrame())
    # 英文列名 —— 恰是旧守卫会误放行的形态
    monkeypatch.setattr("akshare.stock_hsgt_fund_flow_summary_em",
                        lambda: pd.DataFrame({"date": ["2026-10-09"], "x": [1.0]}))
    written = []
    monkeypatch.setattr("data.database.insert_northbound_flow",
                        lambda df: written.append(df))

    out = nb.fetch_northbound_summary()
    captured = capsys.readouterr()

    assert written == [], "缺必需列仍写库 —— 静默写半张表的回归"
    assert "缺少必需列" in (captured.out + captured.err), "缺列未给出可见原因"
    assert not out.empty, "写库失败不得影响返回值"


def test_summary_all_zero_net_skips_write(monkeypatch, capsys):
    """北向净买额全为 0（2024-08 起停止披露）→ 跳过写库，避免用 0 占位污染
    ``fetch_northbound_flow`` 的 ``total_buy`` 序列（同日期主键去重会永久挡住真实值）。"""
    monkeypatch.setattr("data.database.get_northbound_flow_db",
                        lambda n_days=1: pd.DataFrame())
    monkeypatch.setattr("akshare.stock_hsgt_fund_flow_summary_em",
                        lambda: _summary_df(0.0, 0.0))
    written = []
    monkeypatch.setattr("data.database.insert_northbound_flow",
                        lambda df: written.append(df))

    nb.fetch_northbound_summary()
    captured = capsys.readouterr()

    assert written == [], "北向净额全 0 时仍写库 —— 会污染 total_buy 序列"
    assert "跳过写库" in (captured.out + captured.err)


if __name__ == "__main__":       # pragma: no cover - 手动自检入口
    import subprocess
    raise SystemExit(subprocess.call([sys.executable, "-m", "pytest", __file__, "-q"]))
