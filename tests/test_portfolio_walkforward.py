"""组合层 walk-forward（`backtest/portfolio_walkforward.py` + `tools/walk_forward_portfolio.py`）测试。

全部用**合成数据**（构造小 DataFrame / 纯函数入参），**绝不连生产库**；风格对齐
`tests/test_walk_forward.py`。

🔴 证伪力映射（把实现改坏，下列断言必变红）
------------------------------------------------
* `excess_row` 不按 `trades_in_span`（按 `buy_date`）限窗、把区间外成交也计入
    → ``test_excess_row_excludes_trades_outside_span`` 变红（n_real 会从 20 变 60、
      real_avg 被区间外的 -0.50 拖低）。
* `excess_row` 方向算反（`ctrl_mean − real_avg`）
    → ``test_excess_row_positive_when_real_beats_control`` 变红（excess/z 变负）。
* `excess_row` 在 `n_real < min_trades` 时不返回 None（返回 0 或抛异常）
    → ``test_excess_row_insufficient_and_degenerate_inputs`` 变红。
* `aggregate_excess` 把 `None` 当 0 计入、或 `n_pos` 口径错
    → ``test_aggregate_excess_arithmetic`` 变红。
* `window_excess_table` 漏掉样本不足的窗口（按是否有结论决定行数）
    → ``test_window_excess_table_row_count_matches_windows`` 变红。
* CLI `--dry-run` 连库 / 崩溃
    → ``test_cli_dry_run_smoke`` 变红。
* CLI 落盘 JSON 把「窗口元数据」与「逐窗结果」写成同一键（跑完结果行覆盖元数据）
    → ``test_checkpoint_keeps_window_meta_after_run`` 变红（``windows_meta`` 丢失 /
      不再含 ``test_start``）。
* `_load_checkpoint` 不再识别旧的「元数据写在 windows」格式
    → ``test_load_checkpoint_backcompat_migrates_old_windows`` 变红。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from backtest.portfolio_walkforward import (
    aggregate_excess,
    excess_row,
    format_excess_table,
    window_excess_table,
)
from backtest.walk_forward import make_windows


def _trades(pairs) -> pd.DataFrame:
    """``[(buy_date, ret), ...]`` → trades DataFrame（只含 excess 用到的两列）。"""
    return pd.DataFrame({
        "buy_date": pd.to_datetime([p[0] for p in pairs]),
        "ret": [float(p[1]) for p in pairs],
    })


def _bdays(start: str, n: int) -> pd.DatetimeIndex:
    return pd.bdate_range(start, periods=n)


# ────────────────────────── excess_row ──────────────────────────

def test_excess_row_positive_when_real_beats_control():
    """真实笔均 > 对照笔均 → excess > 0 且 z > 0。"""
    days = _bdays("2023-01-02", 40)
    real = _trades([(d, 0.02) for d in days])              # 40 笔，笔均 +2%
    ctrls = [_trades([(d, 0.01 + 0.001 * i) for d in days]) for i in range(4)]

    row = excess_row(real, ctrls, days[0].date(), days[-1].date(), min_trades=20)

    assert row["n_real"] == 40
    assert row["n_ctrl_avg"] == 4
    assert row["real_avg"] == pytest.approx(0.02)
    assert row["ctrl_mean"] == pytest.approx(0.0115)       # (0.010+0.011+0.012+0.013)/4
    assert row["excess"] == pytest.approx(0.02 - 0.0115)
    assert row["excess"] > 0
    assert row["z"] > 0


def test_excess_row_zero_when_real_equals_control():
    """真实笔均 == 对照笔均 → excess ≈ 0、z ≈ 0。"""
    days = _bdays("2023-01-02", 40)
    real = _trades([(d, 0.02) for d in days])
    ctrls = [_trades([(d, v) for d in days]) for v in (0.01, 0.02, 0.03)]

    row = excess_row(real, ctrls, days[0].date(), days[-1].date(), min_trades=20)

    assert row["excess"] == pytest.approx(0.0)
    assert row["z"] == pytest.approx(0.0)


def test_excess_row_excludes_trades_outside_span():
    """🔴 关键：区间外的 trade 绝不计入（这会决定 n_real 与 real_avg）。"""
    days = _bdays("2023-01-02", 60)
    te_s, te_e = days[10].date(), days[29].date()
    inside = list(days[10:30])                              # 20 天
    outside = list(days[:10]) + list(days[30:])             # 40 天

    real = _trades([(d, 0.05) for d in inside] + [(d, -0.50) for d in outside])
    ctrls = [_trades([(d, 0.0) for d in inside + outside])]

    row = excess_row(real, ctrls, te_s, te_e, min_trades=20)

    assert row["n_real"] == 20                              # 区间外 40 笔被剔除
    assert row["real_avg"] == pytest.approx(0.05)           # 未被 -0.50 污染


def test_excess_row_insufficient_and_degenerate_inputs():
    """样本不足 → excess/z 为 None；空 / 单笔 / 零对照 / None 均不抛异常。"""
    days = _bdays("2023-01-02", 5)
    real = _trades([(d, 0.02) for d in days])               # 5 笔 < 20
    ctrls = [_trades([(d, 0.01) for d in days]) for _ in range(3)]

    row = excess_row(real, ctrls, days[0].date(), days[-1].date(), min_trades=20)
    assert row["n_real"] == 5
    assert row["excess"] is None
    assert row["z"] is None
    assert row["better"] is None
    # 单笔
    single = excess_row(_trades([(days[0], 0.01)]), ctrls,
                        days[0].date(), days[-1].date(), min_trades=20)
    assert single["n_real"] == 1 and single["excess"] is None
    # 零对照：样本够也不得抛异常，excess 置 None
    r_noc = excess_row(real, [], days[0].date(), days[-1].date(), min_trades=1)
    assert r_noc["n_ctrl_avg"] == 0 and r_noc["ctrl_mean"] is None
    assert r_noc["excess"] is None and r_noc["z"] is None
    # 空 DataFrame / None
    r_empty = excess_row(pd.DataFrame(), [], days[0].date(), days[-1].date(), min_trades=1)
    assert r_empty["n_real"] == 0 and r_empty["real_avg"] is None
    r_none = excess_row(None, None, days[0].date(), days[-1].date())
    assert r_none["n_real"] == 0 and r_none["excess"] is None


# ────────────────────────── aggregate_excess ──────────────────────────

def test_aggregate_excess_arithmetic():
    """n_pos 与 mean/median/min/max 的算术正确；None 不计入且不抛异常。"""
    rows = [{"excess": 0.01}, {"excess": -0.02}, {"excess": 0.03}, {"excess": None}]
    agg = aggregate_excess(rows)

    assert agg["n_windows"] == 4
    assert agg["n_pos"] == 2                                # 只有 0.01 与 0.03 为正
    assert agg["mean_excess"] == pytest.approx((0.01 - 0.02 + 0.03) / 3)
    assert agg["median_excess"] == pytest.approx(0.01)
    assert agg["min_excess"] == pytest.approx(-0.02)
    assert agg["max_excess"] == pytest.approx(0.03)
    assert agg["excess_list"] == [0.01, -0.02, 0.03, None]

    agg0 = aggregate_excess([])
    assert agg0["n_windows"] == 0 and agg0["n_pos"] == 0
    assert agg0["mean_excess"] is None and agg0["excess_list"] == []


# ────────────────────────── window_excess_table ──────────────────────────

def test_window_excess_table_row_count_matches_windows():
    """行数 == `make_windows` 的窗口数（样本不足的窗口也保留一行）。"""
    cal = [d.date() for d in _bdays("2021-08-02", 400)]
    windows = make_windows(cal, train_len=100, test_len=50, step=50)
    assert len(windows) >= 3

    # 只在首个窗口的 test 段放 40 笔（其余窗口样本不足 → excess=None 但仍出行）
    w0 = windows[0]
    days0 = [d for d in cal if w0["test_start"] <= d <= w0["test_end"]]
    real = _trades([(d, 0.02) for d in days0])
    ctrls = [_trades([(d, 0.01) for d in days0]) for _ in range(2)]

    rows = window_excess_table(real, ctrls, windows, min_trades=20)
    assert len(rows) == len(windows)
    for r in rows:
        assert {"span_start", "span_end", "n_real", "real_avg", "excess", "index"} <= set(r)
    assert rows[0]["excess"] is not None                    # 首窗有结论
    assert all(r["excess"] is None for r in rows[1:])       # 其余窗口样本不足


def test_format_excess_table_smoke():
    """格式化不得抛异常，且 n/a 与百分比两种形态都能出现。"""
    days = _bdays("2023-01-02", 40)
    real = _trades([(d, 0.02) for d in days])
    ctrls = [_trades([(d, 0.01) for d in days])]
    windows = make_windows([d.date() for d in days], 20, 10, 10)
    rows = window_excess_table(real, ctrls, windows, min_trades=20)
    agg = aggregate_excess(rows)
    txt = format_excess_table(rows, agg)
    assert "逐窗超额" in txt and "汇总" in txt
    assert "%" in txt


# ────────────────────────── CLI dry-run ──────────────────────────

def test_cli_dry_run_smoke():
    """`--dry-run` 不连库、不跑回测；走完整链路并打印超额表。"""
    r = subprocess.run(
        [sys.executable, str(_ROOT / "tools" / "walk_forward_portfolio.py"),
         "--dry-run", "--train", "50", "--test", "20", "--step", "20"],
        capture_output=True, text=True, encoding="utf-8", check=False)
    assert r.returncode == 0, r.stderr
    assert "dry-run" in r.stdout
    assert "超额" in r.stdout


# ────────────────────────── checkpoint 键语义（windows_meta vs windows） ──────────────────────────

def test_load_checkpoint_backcompat_migrates_old_windows(tmp_path):
    """🔴 旧 checkpoint（窗口元数据写在 ``windows``、无 ``windows_meta``）载入即迁移。

    证伪力：去掉 ``_load_checkpoint`` 的兼容分支 → ``windows_meta`` 不存在 → 变红。
    """
    import tools.walk_forward_portfolio as wfp

    old = tmp_path / "old.json"
    old.write_text(json.dumps({
        "cal": ["2021-08-02", "2021-08-03"],
        "windows": [{"index": 0, "test_start": "2021-08-02", "test_end": "2021-08-03"}],
        "runs": {},
    }), encoding="utf-8")
    d = wfp._load_checkpoint(old)
    assert d is not None
    assert d["windows_meta"] == [
        {"index": 0, "test_start": "2021-08-02", "test_end": "2021-08-03"}]
    assert "windows" not in d                      # 旧键已迁移，不留歧义

    # 新格式（结果行在 windows、元数据在 windows_meta）不得被误迁移
    new = tmp_path / "new.json"
    new.write_text(json.dumps({
        "cal": [], "runs": {},
        "windows": [{"index": 0, "span_start": "2021-08-02", "span_end": "2021-08-03"}],
        "windows_meta": [{"index": 0, "test_start": "2021-08-02", "test_end": "2021-08-03"}],
    }), encoding="utf-8")
    d2 = wfp._load_checkpoint(new)
    assert d2["windows_meta"][0]["test_start"] == "2021-08-02"
    assert d2["windows"][0]["span_start"] == "2021-08-02"


def test_checkpoint_keeps_window_meta_after_run(monkeypatch, tmp_path):
    """🔴 跑完后 ``windows_meta``（含 test_start/test_end）仍在、``windows`` 是结果行。

    不连库：monkeypatch 掉取数与回测重活，只驱动 ``main()`` 的落盘链路。
    证伪力：把落盘改回「结果行覆盖窗口元数据」→ ``windows_meta`` 丢失 / 不再含
    ``test_start`` → 本测试变红。
    """
    import backtest.daily_data as dd
    import tools.portfolio_backtest as pb
    import tools.walk_forward_portfolio as wfp

    days = pd.bdate_range("2021-08-02", periods=120)

    class _DummyCon:
        def close(self):
            pass

    monkeypatch.setattr(wfp, "_open_db", lambda db: (_DummyCon(), False))
    monkeypatch.setattr(dd, "load_names", lambda con: {})
    monkeypatch.setattr(dd, "load_book", lambda con, ma, f, names: {"AAA": {"x": 1}})
    monkeypatch.setattr(pb, "build_panel",
                        lambda book, params, scorer: {"AAA": {"dates": list(days)}})

    def _fake_run(panel, all_dates, *args, **kwargs):
        bd = pd.to_datetime(all_dates[:30])
        return {"trades": pd.DataFrame({
            "buy_date": bd, "ret": [0.01] * len(bd), "pnl": [100.0] * len(bd)})}

    monkeypatch.setattr(pb, "run_portfolio", _fake_run)

    out = tmp_path / "wf.json"
    rc = wfp.main(["--out", str(out), "--train", "20", "--test", "10", "--step", "10",
                   "--random-control", "2"])
    assert rc == 0

    d = json.loads(out.read_text(encoding="utf-8"))
    assert "windows_meta" in d, "窗口元数据键被结果行覆盖（键语义冲突回归）"
    meta = d["windows_meta"]
    assert meta and all("test_start" in w and "test_end" in w for w in meta)
    assert d.get("windows")
    assert all("span_start" in r and "test_start" not in r for r in d["windows"])

    cal = [pd.Timestamp(x).date() for x in days]
    exp = make_windows(cal, 20, 10, 10)
    assert [m["test_start"] for m in meta] == [str(w["test_start"]) for w in exp]
    assert [m["test_end"] for m in meta] == [str(w["test_end"]) for w in exp]
    assert [m["index"] for m in meta] == [w["index"] for w in exp]


if __name__ == "__main__":       # pragma: no cover - 手动自检入口
    raise SystemExit(subprocess.call([sys.executable, "-m", "pytest", __file__, "-q"]))
