"""`tools/portfolio_backtest.py` 的口径测试 —— 全合成数据、**不连库**。

覆盖两处审计缺陷：
* ``metrics()`` 的年化周期数必须是全库口径 252（不是旧字面量 250）；
* 回测产物落盘时必须同写 ``.meta.json`` 配置戳，让陈旧 CSV 能自证口径。

证伪力映射（把实现改坏，下列断言必变红）
----------------------------------------
* ``metrics`` 年化改回字面量 ``250.0`` → ``test_metrics_cagr_uses_252_not_250``
  变红（2**(252/252)-1=1.0 vs 2**(250/252)-1≈0.9890）。
* 落盘方不再写 meta / 漏字段 → ``test_write_artifact_meta_stamps_config`` 变红。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tools.portfolio_backtest import metrics, write_artifact_meta


def test_metrics_cagr_uses_252_not_250():
    """年化周期数必须用 252：建 252 个交易日、净值翻倍的已知 CAGR。

    252 期 → cagr = 2**(252/252)-1 = 1.0；若误用 250 → 2**(250/252)-1 ≈ 0.9890。
    证伪力：把常量改回 250.0 本测试必红。
    """
    days = 252
    eq = pd.DataFrame({"equity": [1.0] * (days - 1) + [2.0]})
    t = pd.DataFrame(columns=["pnl", "ret", "hold_days"])

    m = metrics({"trades": t, "equity": eq}, init_cash=1.0)

    assert m["cagr"] == pytest.approx(1.0, abs=5e-5)
    assert m["cagr"] != pytest.approx(2.0 ** (250 / 252) - 1.0, abs=5e-5)


def test_write_artifact_meta_stamps_config(tmp_path):
    """落盘产物旁必须写 ``<名>.meta.json``，含配置戳 + 笔均 + 次数 + 时间戳。"""
    trades = pd.DataFrame({"ret": [0.01, 0.03]})
    cfg = {"top_n": 5, "slots": 20, "init_cash": 1_000_000.0,
           "preset": "allowup", "score": "composite", "random_mode": "shuffle"}

    p = write_artifact_meta(tmp_path / "_portfolio_trades.csv",
                            trades=trades, config=cfg, n_runs=7)

    assert Path(p).name == "_portfolio_trades.meta.json"
    d = json.loads(Path(p).read_text(encoding="utf-8"))
    for k, v in cfg.items():
        assert d[k] == v, f"配置戳缺字段 {k}"
    assert d["pooled_avg_ret"] == pytest.approx(0.02)
    assert d["n_trades"] == 2
    assert d["n_runs"] == 7
    assert isinstance(d["generated_at"], str) and d["generated_at"]


def test_write_artifact_meta_handles_empty(tmp_path):
    """空 trades 不得抛异常：pooled_avg_ret 置 None、n_trades=0。"""
    p = write_artifact_meta(tmp_path / "_portfolio_trades.csv",
                            trades=pd.DataFrame(), config={"top_n": 1}, n_runs=0)
    d = json.loads(Path(p).read_text(encoding="utf-8"))
    assert d["pooled_avg_ret"] is None
    assert d["n_trades"] == 0


if __name__ == "__main__":       # pragma: no cover - 手动自检入口
    raise SystemExit(pytest.main([__file__, "-q"]))
