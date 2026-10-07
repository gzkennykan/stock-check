"""walk-forward 验证器（`backtest/walk_forward.py` + `tools/walk_forward.py`）测试。

全部用**合成数据**（构造小 df / 纯函数入参），**绝不连生产库**；风格对齐
`tests/test_stale_snapshot_guard.py`（临时对象 + 纯函数直打）。

🔴 证伪力映射（把实现改坏，下列断言必变红）
------------------------------------------------
* `make_windows` 改用**自然日**比较（如 `test_start + Timedelta(test_len)` 选 test 段）
    → ``test_window_boundaries_are_trading_day_indexed_not_natural_date`` 变红
      （含 2020→2024 长间隔，自然日算术会落到不存在的日期）。
* `make_windows` 允许 train/test 重叠或丢弃不完整窗口的规则被破坏
    → ``test_make_windows_counts_by_trading_day``、``test_make_windows_insufficient_returns_empty`` 变红。
* `select_best_params` 去掉确定性 tie-break（改为 max 取首个）
    → ``test_select_best_params_tie_break_deterministic`` 变红。
* `permutation_z` 在 len<2 / sd==0 时返回 0 或抛异常
    → ``test_permutation_z_insufficient``、``test_permutation_z_zero_std`` 变红。
* `aggregate_windows` 自己算 sharpe/IR 或空输入抛异常
    → ``test_aggregate_windows_basic``、``test_aggregate_windows_empty`` 变红。
* warmup/train 段成交混入 test（去掉 `mask_signals`/`trades_in_span` 的限窗）
    → ``test_warmup_trades_do_not_leak_into_test_window`` 变红。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from backtest.daily_engine import DailyConfig, backtest_daily, prepare_daily  # noqa: E402
from backtest.walk_forward import (  # noqa: E402
    aggregate_windows, make_windows, mask_signals, permutation_z,
    select_best_params, trades_in_span, window_rows,
)
from strategies.daily_pullback import generate_signals  # noqa: E402
from tools.walk_forward import build_variant_grid, run_walk_forward  # noqa: E402


# ─────────────────────────── make_windows ───────────────────────────

def _bdays(start: str, n: int) -> list:
    return [d.date() for d in pd.bdate_range(start, periods=n)]


def test_make_windows_counts_by_trading_day():
    """窗口数符合公式；train/test 相邻且不重叠；边界精确落在交易日索引上。"""
    days = _bdays("2020-01-01", 300)
    ws = make_windows(days, train_len=100, test_len=50, step=50)

    # i*step + train + test <= n → i <= (300-150)/50 = 3 → 4 个窗口
    assert len(ws) == 4

    for w in ws:
        a = w["index"] * 50
        assert w["train_start"] == days[a]
        assert w["train_end"] == days[a + 99]
        assert w["test_start"] == days[a + 100]
        assert w["test_end"] == days[a + 149]

        i_te = days.index(w["train_end"])
        i_ts = days.index(w["test_start"])
        i_tbs = days.index(w["train_start"])
        i_tee = days.index(w["test_end"])
        # train/test 相邻（test_start 就是 train_end 的下一个交易日）
        assert i_ts == i_te + 1
        # 不重叠：train 行号 [a, a+99]，test 行号 [a+100, a+149]
        assert i_tbs == a and i_tee == a + 149 and i_te == a + 99


def test_make_windows_insufficient_returns_empty():
    """test 不足 test_len → 整窗丢弃；全无完整窗口 → []。"""
    days = _bdays("2020-01-01", 140)
    assert make_windows(days, train_len=100, test_len=50, step=50) == []
    # 非正参数 → []（防死循环）
    assert make_windows(days, 0, 50, 50) == []
    assert make_windows(days, 100, 50, 0) == []


def test_make_windows_step_gt_test_len_leaves_gap():
    """step > test_len 时，相邻窗口的 test 段之间出现交易日空档（允许，但行为要固定）。"""
    days = _bdays("2020-01-01", 300)
    ws = make_windows(days, train_len=100, test_len=20, step=50)
    assert len(ws) == 4
    # window0 test = days[100:120]，window1 test = days[150:170] → 120..149 空档
    assert days.index(ws[0]["test_end"]) + 1 < days.index(ws[1]["test_start"])


def test_window_boundaries_are_trading_day_indexed_not_natural_date():
    """🔴 证伪用例：含长间隔的交易日序列，窗口边界必须仍按**交易日索引**。

    序列 = 2020 年 10 个交易日 + 2024 年 10 个交易日（自然日相隔 ~4 年）。
    window1 的 test 段起点必须是**交易日紧邻**的 2024-01-01，而不是任何自然日算术结果。
    """
    block_a = _bdays("2020-01-01", 10)
    block_b = _bdays("2024-01-01", 10)
    days = block_a + block_b
    ws = make_windows(days, train_len=5, test_len=5, step=5)
    assert len(ws) == 3

    # window0：train=a[0:5]，test=a[5:10]
    assert ws[0]["train_start"] == block_a[0]
    assert ws[0]["test_end"] == block_a[9]

    # window1：train=a[5:10]（2020），test=b[0:5]（2024）——自然日相隔约 4 年
    assert ws[1]["train_end"] == block_a[9]
    assert ws[1]["test_start"] == block_b[0]
    assert ws[1]["test_end"] == block_b[4]

    # 交易日索引相邻：train_end 的下一个交易日就是 test_start
    assert days.index(ws[1]["test_start"]) == days.index(ws[1]["train_end"]) + 1
    # 相邻窗口的推进严格按 step=5 个交易日
    assert days.index(ws[1]["train_start"]) - days.index(ws[0]["train_start"]) == 5


# ─────────────────────── select_best_params ───────────────────────

def test_select_best_params_argmax():
    s = {"a": 1.0, "b": 3.0, "c": 2.0}
    assert select_best_params(s) == "b"
    assert select_best_params(s, maximize=False) == "a"


def test_select_best_params_tie_break_deterministic():
    """并列时按确定性规则取字典序最小 key，且反复调用结果一致。"""
    s = {"zeta": 2.0, "alpha": 2.0, "mid": 2.0}
    assert select_best_params(s) == "alpha"
    assert select_best_params(s) == select_best_params(s)


def test_select_best_params_empty():
    assert select_best_params({}) is None


# ────────────────────────── permutation_z ──────────────────────────

def test_permutation_z_hand_computed():
    """手工算例：null=[1..5]、real=3.5 → z=(3.5-3)/std(ddof=1)，百分位 3/5（1,2,3<3.5）。"""
    null = [1.0, 2.0, 3.0, 4.0, 5.0]
    real = 3.5
    z, better = permutation_z(real, null)
    exp_sd = float(np.std(null, ddof=1))
    exp_z = (real - float(np.mean(null))) / exp_sd
    assert z == pytest.approx(exp_z)
    assert better == pytest.approx(3 / 5)


def test_permutation_z_insufficient():
    assert permutation_z(5.0, [1.0]) == (None, None)
    assert permutation_z(5.0, []) == (None, None)


def test_permutation_z_zero_std():
    assert permutation_z(5.0, [2.0, 2.0, 2.0]) == (None, None)


def test_permutation_z_matches_existing_formula():
    """与仓内 4 处既有实现公式逐字一致：z=(real-mean)/std(null,ddof=1)。"""
    rng = np.random.default_rng(0)
    null = rng.normal(0.0, 0.01, size=200)
    real = 0.02
    z, _ = permutation_z(real, null)
    exp = (real - float(np.mean(null))) / float(np.std(null, ddof=1))
    assert z == pytest.approx(exp)


# ───────────────────────── aggregate_windows ─────────────────────────

def test_aggregate_windows_basic():
    pw = [
        {"net_per_trade": 0.01, "sharpe": 1.0, "ir": 0.5, "best_params": "v1"},
        {"net_per_trade": -0.02, "sharpe": 2.0, "ir": 1.5, "best_params": "v1"},
        {"net_per_trade": 0.03, "sharpe": None, "ir": None, "best_params": "v2"},
    ]
    agg = aggregate_windows(pw)
    assert agg["n_windows"] == 3
    assert agg["oos_positive_fraction"] == pytest.approx(2 / 3)
    assert agg["net_per_trade_mean"] == pytest.approx(0.02 / 3)
    assert agg["net_per_trade_median"] == pytest.approx(0.01)
    assert agg["net_per_trade_min"] == pytest.approx(-0.02)
    assert agg["net_per_trade_max"] == pytest.approx(0.03)
    assert agg["sharpe_median"] == pytest.approx(1.5)      # None 被忽略
    assert agg["ir_median"] == pytest.approx(1.0)
    assert agg["param_wins"] == {"v1": 2, "v2": 1}
    assert agg["top_param"] == "v1"


def test_aggregate_windows_empty_and_none():
    agg = aggregate_windows([])
    assert agg["n_windows"] == 0
    assert agg["net_per_trade_mean"] is None
    assert agg["oos_positive_fraction"] is None
    assert agg["param_wins"] == {}
    assert agg["top_param"] is None
    # net_per_trade=None（无成交窗口）不得炸
    agg2 = aggregate_windows([
        {"net_per_trade": None, "sharpe": None, "ir": None, "best_params": "v1"},
        {"net_per_trade": 0.01, "sharpe": 1.0, "ir": 0.2, "best_params": "v1"},
    ])
    assert agg2["net_per_trade_mean"] == pytest.approx(0.01)


# ────────────────────── warmup 不泄漏（核心） ──────────────────────

def _synth_df(n: int = 120, symbol: str = "600000") -> pd.DataFrame:
    """合成日线：每 5 日一个「+4% 放量 → 次日缩量小跌」组合，制造 pullback 信号。"""
    close = [10.0]
    vol = [1.0e6]
    for k in range(1, n):
        if k % 5 == 0:
            close.append(close[-1] * 1.04)
            vol.append(2.0e6)
        elif k % 5 == 1:
            close.append(close[-1] * 0.99)
            vol.append(3.0e5)
        else:
            close.append(close[-1] * 1.001)
            vol.append(8.0e5)
    close = np.asarray(close)
    dates = [d.date() for d in pd.bdate_range("2023-01-02", periods=n)]
    return pd.DataFrame({
        "trade_date": dates,
        "open": close * 0.995,
        "high": close * 1.015,
        "low": close * 0.985,
        "close": close,
        "volume": np.asarray(vol),
        "factor": np.ones(n),
    })


def test_warmup_trades_do_not_leak_into_test_window():
    """窗口产出的成交，其 buy_date 必须全部落在该窗口 test 段内。"""
    df = _synth_df(120)
    days = list(pd.to_datetime(df["trade_date"]).dt.date)
    params = build_variant_grid("pullback", "variants")["shrink_base"]
    sig = generate_signals(df, params)
    assert sig.any(), "合成数据未触发出信号，测试会失真"

    prep = prepare_daily(df, "600000", None)
    cfg = DailyConfig(max_hold_days=3, stop_loss=None, take_profit=None)

    te_s, te_e = days[70], days[95]

    # ① 限窗后：trades_in_span 不应删掉任何窗内成交，且全部在 test 段
    masked = mask_signals(sig, days, te_s, te_e)
    r_masked = backtest_daily(prep, masked, "600000", None, cfg)
    w = trades_in_span(r_masked["trades"], te_s, te_e)
    assert len(w) == len(r_masked["trades"])          # 无窗内成交被误删
    assert len(w) > 0                                  # 该窗确有成交
    bd = pd.to_datetime(w["buy_date"]).dt.date
    assert (bd >= te_s).all() and (bd <= te_e).all()   # 无窗内越界

    # ② 反证：不对信号限窗时，确有窗外的成交（证明 mask/filter 是必要的）
    r_full = backtest_daily(prep, sig, "600000", None, cfg)
    leaked = trades_in_span(r_full["trades"], te_s, te_e)
    assert len(r_full["trades"]) > len(leaked)

    # ③ window_rows 的行号范围应与日期掩码一致
    lo, hi = window_rows(days, te_s, te_e)
    assert lo == 70 and hi == 95


# ───────────────────────── 集成（合成 book） ─────────────────────────

def test_run_walk_forward_structure():
    book = {"600000": _synth_df(120)}
    names = {"600000": "测试股"}
    cfg = DailyConfig(max_hold_days=5, stop_loss=None, take_profit=None)
    grid = build_variant_grid("pullback", "variants")

    res = run_walk_forward(book, names, "pullback", grid, cfg,
                           train_len=40, test_len=20, step=20)

    assert res["n_symbols"] == 1
    assert res["n_windows"] >= 1
    for w in res["windows"]:
        for key in ("index", "train_start", "train_end", "test_start", "test_end",
                    "best_params", "n_test_trades", "net_per_trade", "sharpe", "ir"):
            assert key in w
        assert w["best_params"] in grid
    agg = res["aggregate"]
    for key in ("n_windows", "oos_positive_fraction", "net_per_trade_median",
                "param_wins", "top_param"):
        assert key in agg


def test_run_walk_forward_empty_book():
    res = run_walk_forward({}, {}, "pullback",
                           build_variant_grid("pullback", "variants"),
                           DailyConfig(), train_len=40, test_len=20, step=20)
    assert res["n_symbols"] == 0
    assert res["n_windows"] == 0
    assert res["aggregate"]["n_windows"] == 0


def test_window_ir_uses_dense_daily_series():
    """窗口 IR 必须用**逐日**序列（无成交日填 0），否则跟踪误差退化 → IR 爆表。"""
    from tools.walk_forward import _window_ir

    idx = pd.bdate_range("2023-01-02", periods=20)
    bm = pd.Series(np.linspace(-0.002, 0.002, 20), index=idx)
    trades = pd.DataFrame({"sell_date": [idx[5], idx[10], idx[15]],
                           "pnl": [1000.0, -500.0, 800.0]})
    ir = _window_ir(trades, bm, idx[0].date(), idx[-1].date(), 1_000_000.0)
    assert ir is not None and np.isfinite(ir)
    assert abs(ir) < 50                       # 稀疏序列会得到 |IR| ~ 1e3 量级
    # 无成交 → None；无基准 → None
    assert _window_ir(trades.iloc[0:0], bm, idx[0].date(), idx[-1].date(), 1e6) is None
    assert _window_ir(trades, None, idx[0].date(), idx[-1].date(), 1e6) is None


def test_cli_dry_run_smoke():
    """`--dry-run` 只切窗、不连库；输出含窗口表。"""
    r = subprocess.run(
        [sys.executable, str(_ROOT / "tools" / "walk_forward.py"),
         "--dry-run", "--train", "50", "--test", "20", "--step", "20"],
        capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    assert "完整窗口" in r.stdout
    assert "test" in r.stdout


if __name__ == "__main__":       # pragma: no cover - 手动自检入口
    raise SystemExit(subprocess.call([sys.executable, "-m", "pytest", __file__, "-q"]))
