"""
组合层 walk-forward CLI —— 一次全样本回测 + universe 随机对照，切出逐窗超额。

核心成本优化（必读）
--------------------
`tools/portfolio_backtest.run_portfolio` 的 `split_date` **只过滤 trades、不过滤
equity**（见该文件 :312-313）。因此**一次 `split_date=None` 的运行就能拿到全样本
trades**，之后在内存里按 `buy_date` 切任意 test 区间即可 —— **不要为每个窗口重跑
一次回测**。

落盘 JSON 的键语义（改动前必读）
--------------------------------
`--out` 的增量 JSON 用**不同键**承载「窗口元数据」与「逐窗结果」，二者语义不同、
**不得复用同一键**：

* ``windows_meta``：``make_windows`` 产出的窗口**元数据**
  （``index/test_start/test_end``），每次 ``_save`` 都写；
* ``windows``：跑完后 ``window_excess_table`` 产出的**结果行**
  （``index/span_start/span_end/n_real/...``），仅在 ``main`` 结尾随其它汇总一起写；
* ``runs`` / ``cal``：已完成运行与交易日历，供续跑。

（历史陷阱：旧版曾把窗口元数据也写在 ``windows`` 键下，跑完又被结果行覆盖，导致
``windows`` 的含义随运行阶段漂移、丢掉 ``test_start``。``_load_checkpoint`` 对旧文件
向后兼容——若 ``windows[0]`` 含 ``test_start`` 且无 ``windows_meta``，即视为旧格式迁移。）

流程：
    1) `load_book` → `build_panel` 一次（约 42s）；
    2) 跑 **1 次真实**（`randomize=False`）+ **N 次 universe 对照**
       （`randomize=True, seed=42+1000*(k+1), random_mode="universe"`）；
    3) `make_windows` 生成 test 区间 → `window_excess_table` → `aggregate_excess`；
    4) 打印「全样本池化超额」+「逐窗超额表」；`--out` 落 JSON（逐次增量，可续跑）。

用法::

    # 不连库、不跑回测，用 3 个 OOS 窗口的合成 trades 走完整链路
    python tools/walk_forward_portfolio.py --dry-run
    # 真机全市场
    python tools/walk_forward_portfolio.py --limit 0 --random-control 8 --out wf.json

退出码：0 正常；2 参数/数据问题。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import numpy as np
import pandas as pd

DEFAULT_DB = ROOT / "data_cache" / "stock_system.duckdb"


# ────────────────────────── 取数 ──────────────────────────

def _open_db(db_path):
    """返回 ``(con, should_close)``；失败抛 ``RuntimeError``（由 main 转为退出码 2）。"""
    from config import DB_PATH
    if str(db_path) == str(DB_PATH):
        from data.database import get_connection
        last = None
        for _ in range(2):                     # 库被独占时重试一次
            try:
                return get_connection(), False
            except Exception as e:             # noqa: BLE001  IOException / WinError 32
                last = e
        raise RuntimeError(f"打开数据库失败（应用可能正在占用）: {last}")
    import duckdb
    p = Path(db_path)
    if not p.exists():
        raise RuntimeError(f"数据库不存在: {p}")
    return duckdb.connect(str(p), read_only=True), True


# ────────────────────────── 落盘 / 续跑 ──────────────────────────

def _df_to_records(df) -> dict:
    """把 trades DataFrame 压成 ``{buy_date, ret}`` 两列（excess 只用到这两列）。"""
    if df is None or len(df) == 0:
        return {"buy_date": [], "ret": []}
    bd = pd.to_datetime(df["buy_date"]).dt.strftime("%Y-%m-%d").tolist()
    rt = pd.to_numeric(df["ret"], errors="coerce").astype(float).tolist()
    return {"buy_date": bd, "ret": rt}


def _records_to_df(rec) -> pd.DataFrame:
    return pd.DataFrame({
        "buy_date": pd.to_datetime(rec.get("buy_date", [])),
        "ret": rec.get("ret", []),
    })


def _load_checkpoint(path):
    """读回增量 JSON；无文件 / 结构不符 → ``None``（不抛异常）。"""
    if path is None:
        return None
    try:
        if not Path(path).exists():
            return None
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(d, dict) and "runs" in d and "cal" in d:
            ws = d.get("windows")
            # 向后兼容旧 checkpoint：旧文件把**窗口元数据**放在 "windows"（行含
            # test_start）；新文件 "windows" 是结果行（行含 span_start）、元数据在
            # "windows_meta"。把旧格式迁移到 windows_meta，调用方只见一种语义。
            if (isinstance(ws, list) and ws and isinstance(ws[0], dict)
                    and "test_start" in ws[0] and "windows_meta" not in d):
                d["windows_meta"] = d.pop("windows")
            return d
    except Exception:                          # noqa: BLE001, S110  坏 JSON 视为无 checkpoint
        pass
    return None


def _jsonable(obj):
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, (pd.Timestamp,)):
        return obj.isoformat()
    if hasattr(obj, "isoformat"):              # datetime.date / datetime
        return obj.isoformat()
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating,)):
        return float(obj)
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    return obj


def _avg(df) -> float | None:
    if df is None or len(df) == 0:
        return None
    vals = pd.to_numeric(df["ret"], errors="coerce").to_numpy(dtype=float)
    vals = vals[np.isfinite(vals)]
    return float(vals.mean()) if vals.size else None


def _pct(v) -> str:
    if v is None or not np.isfinite(np.asarray(v, dtype=float)):
        return "n/a"
    return f"{float(v) * 100:+.4f}%"


def _num(v) -> str:
    if v is None or not np.isfinite(np.asarray(v, dtype=float)):
        return "n/a"
    return f"{float(v):+.2f}"


def _direction(row) -> str:
    n = row.get("n_ctrl_avg") or 0
    b = row.get("better")
    if b is None or not n:
        return "n/a"
    return f"{round(float(b) * n)}/{n}"


# ────────────────────────── dry-run（合成数据，不连库） ──────────────────────────

def _synth_trades(cal, windows, base_ret, jitter, seed, n_per_day=2) -> pd.DataFrame:
    """在窗口 test 段内生成合成 trades（确定性的）。"""
    rng = np.random.default_rng(seed)
    rows = []
    for w in windows:
        span = [d for d in cal if w["test_start"] <= d <= w["test_end"]]
        for day in span:
            for _ in range(n_per_day):
                rows.append({"buy_date": pd.Timestamp(day),
                             "ret": base_ret + jitter * rng.standard_normal()})
    return pd.DataFrame(rows)


def _print_dry_run(a) -> None:
    """不连库、不跑回测；用 3 个 OOS 窗口的合成 trades 走完整链路后打印。"""
    from backtest.portfolio_walkforward import (
        aggregate_excess,
        format_excess_table,
        window_excess_table,
    )
    from backtest.walk_forward import make_windows

    # 交易日数 = train + test + 2*step → 恰好 3 个完整窗口（i = 0,1,2）。
    periods = a.train + a.test + 2 * a.step
    cal = [d.date() for d in pd.bdate_range("2021-08-02", periods=periods)]
    windows = make_windows(cal, a.train, a.test, a.step)[:3]

    print(f"[dry-run] 合成交易日历 {len(cal)} 天 "
          f"（{cal[0]} ~ {cal[-1]}）；train={a.train} test={a.test} step={a.step}")
    print(f"[dry-run] OOS 窗口 {len(windows)} 个（模拟真实→对照的超额链路，无 DB / 无回测）")

    real = _synth_trades(cal, windows, base_ret=0.015, jitter=0.006, seed=1)
    ctrls = [_synth_trades(cal, windows, base_ret=0.010, jitter=0.004,
                           seed=100 + k) for k in range(max(a.random_control, 1))]
    print(f"[dry-run] 合成真实 trades={len(real)}；"
          f"对照 {len(ctrls)} 组，各 trades={len(ctrls[0]) if ctrls else 0}")

    rows = window_excess_table(real, ctrls, windows, min_trades=20)
    agg = aggregate_excess(rows)
    pooled = window_excess_table(
        real, ctrls, [{"index": "pooled", "test_start": cal[0], "test_end": cal[-1]}],
        min_trades=20,
    )[0]
    print("\n[dry-run] 全样本池化超额（合成）： "
          f"真实笔均={_pct(pooled['real_avg'])}  对照笔均={_pct(pooled['ctrl_mean'])}  "
          f"超额={_pct(pooled['excess'])}  z={_num(pooled['z'])}  "
          f"方向={_direction(pooled)}")
    print()
    print(format_excess_table(rows, agg))
    print("\n[dry-run] 链路完整、退出码 0。")


# ────────────────────────── 主流程 ──────────────────────────

def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="组合层 walk-forward（一次全样本回测 + universe 随机对照 → 逐窗超额）")
    ap.add_argument("--top-n", type=int, default=500, help="每天最多新开几笔")
    ap.add_argument("--slots", type=int, default=1500, help="最大并发持仓数")
    ap.add_argument("--init-cash", type=float, default=1_000_000_000.0)
    ap.add_argument("--max-hold", type=int, default=20)
    ap.add_argument("--stop-loss", type=float, default=0.10, help="<=0 表示关闭")
    ap.add_argument("--take-profit", type=float, default=0.20, help="<=0 表示关闭")
    ap.add_argument("--preset", default="allowup")
    ap.add_argument("--score", default="composite")
    ap.add_argument("--random-control", type=int, default=8, help="universe 对照次数 N")
    ap.add_argument("--random-mode", default="universe", choices=["universe", "shuffle"],
                    help="universe=对照买全市场随机股（唯一决策口径）")
    ap.add_argument("--train", type=int, default=252, help="train 段交易日数（切窗用）")
    ap.add_argument("--test", type=int, default=63, help="test 段交易日数")
    ap.add_argument("--step", type=int, default=63, help="窗口推进步长（交易日）")
    ap.add_argument("--limit", type=int, default=0,
                    help="限符号数，0=全市场（限符号数用于 smoke）")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--min-amount", type=float, default=2e7)
    ap.add_argument("--include-st", action="store_true",
                    help="不剔除 ST / *ST（默认剔除）。⚠️ 口径与 CANONICAL_ALPHA 不同，仅供宇宙敏感性对照")
    ap.add_argument("--exclude-high-vr", type=float, default=0.0, metavar="FRAC",
                    help="按当日截面剔除量比（volume/MA20(volume)）最高的比例，"
                         "0=关闭（默认，与改造前等价），0.20=剔除最高 20%%")
    ap.add_argument("--exclude-lhb-days", type=int, default=0, metavar="N",
                    help="剔除「近 N 个自然日内上过龙虎榜」的股票，0=关闭（默认）。"
                         "依据 docs/lhb_event_2026-10-19.md：上榜后 5 日超额 -1.37%%、20 日 -3.80%%")
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--out", default="", help="增量 JSON 路径（可选；中断后可续跑）")
    ap.add_argument("--dry-run", action="store_true",
                    help="不连库、不跑回测，用合成 trades 走完整链路")
    return ap


def main(argv=None) -> int:
    a = _build_parser().parse_args(argv)

    if a.dry_run:
        _print_dry_run(a)
        return 0

    if a.train <= 0 or a.test <= 0 or a.step <= 0:
        print("[error] --train/--test/--step 必须为正整数", file=sys.stderr)
        return 2
    if a.random_control < 0:
        print("[error] --random-control 不能为负", file=sys.stderr)
        return 2
    if not (0.0 <= a.exclude_high_vr < 1.0):
        print("[error] --exclude-high-vr 必须落在 [0, 1)", file=sys.stderr)
        return 2

    from backtest.daily_data import load_book, load_names
    from backtest.portfolio_walkforward import (
        aggregate_excess,
        excess_row,
        format_excess_table,
        window_excess_table,
    )
    from backtest.walk_forward import make_windows
    from strategies.daily_pullback import PRESETS
    from tools.portfolio_backtest import (
        SCORERS, build_panel, compute_lhb_exclusion, compute_vr_exclusion, run_portfolio,
    )

    if a.score not in SCORERS:
        print(f"[error] 未知 --score {a.score}（可选 {list(SCORERS)}）", file=sys.stderr)
        return 2
    if a.preset not in PRESETS:
        print(f"[error] 未知 --preset {a.preset}（可选 {list(PRESETS)}）", file=sys.stderr)
        return 2

    sl = a.stop_loss if a.stop_loss > 0 else None
    tp = a.take_profit if a.take_profit > 0 else None
    out_path = Path(a.out) if a.out else None
    ckpt = _load_checkpoint(out_path)

    t0 = time.time()
    try:
        con, should_close = _open_db(a.db)
    except Exception as e:                      # noqa: BLE001  取数失败 → 退出码 2
        print(f"[error] {e}", file=sys.stderr)
        return 2
    try:
        names = load_names(con)
        book = load_book(con, a.min_amount, not a.include_st, names)
    finally:
        if should_close:
            con.close()

    if a.limit and a.limit > 0 and len(book) > a.limit:
        keys = sorted(book)[:a.limit]          # 前 N 只（确定性）
        book = {k: book[k] for k in keys}
    print(f"标的 {len(book)} 只（t0 +{time.time() - t0:.0f}s）")
    if not book:
        print("[error] 无可用标的（检查 --limit / --min-amount / 数据库）", file=sys.stderr)
        return 2

    params = dict(PRESETS[a.preset])
    scorer = SCORERS[a.score]

    tp0 = time.time()
    panel = build_panel(book, params, scorer)
    all_dates = np.array(sorted({d for p in panel.values() for d in p["dates"]}),
                         dtype="datetime64[ns]")
    print(f"[panel] {len(panel)} 只 / {len(all_dates)} 交易日  耗时 {time.time() - tp0:.0f}s")

    # 两个剔除开关可叠加：都关时 exclude=None（逐位等价旧行为）
    exclude = None
    if a.exclude_high_vr > 0:
        te = time.time()
        exclude = compute_vr_exclusion(panel, all_dates, frac=a.exclude_high_vr)
        n_flag = int(sum(int(x.sum()) for x in exclude.values()))
        print(f"[exclude] 量比最高 {a.exclude_high_vr:.0%} 剔除："
              f"{n_flag:,} 个 (股票,日) 被标记  耗时 {time.time() - te:.1f}s")
    if a.exclude_lhb_days > 0:
        te = time.time()
        ex_lhb = compute_lhb_exclusion(con, panel, days=a.exclude_lhb_days)
        n_lhb = int(sum(int(x.sum()) for x in ex_lhb.values()))
        print(f"[exclude] 近 {a.exclude_lhb_days} 日上过龙虎榜 剔除："
              f"{n_lhb:,} 个 (股票,日) 被标记  耗时 {time.time() - te:.1f}s")
        exclude = ex_lhb if exclude is None else {
            s: (exclude[s] | ex_lhb[s]) for s in exclude}

    cal = [pd.Timestamp(d).date() for d in all_dates]
    windows = make_windows(cal, a.train, a.test, a.step)
    print(f"[windows] train={a.train} test={a.test} step={a.step} → 完整窗口 {len(windows)} 个")

    runs: dict[str, pd.DataFrame] = {}
    if ckpt is not None:
        for k, v in ckpt.get("runs", {}).items():
            runs[k] = _records_to_df(v)
        if runs:
            print(f"[resume] 从 {out_path} 载入已完成 {len(runs)} 次运行，将跳过它们")

    config = {
        "top_n": a.top_n, "slots": a.slots, "init_cash": a.init_cash,
        "max_hold": a.max_hold, "stop_loss": sl, "take_profit": tp,
        "preset": a.preset, "score": a.score,
        "random_control": a.random_control, "random_mode": a.random_mode,
        "exclude_high_vr": a.exclude_high_vr,
        "exclude_lhb_days": a.exclude_lhb_days,
        "train": a.train, "test": a.test, "step": a.step,
        "limit": a.limit, "seed": a.seed, "n_symbols": len(book),
        "n_days": len(all_dates),
    }

    def _save(extra=None):
        if out_path is None:
            return
        data = {
            "config": config,                 # 每次增量落盘都带口径，中断后可自证
            "cal": [str(d) for d in cal],
            "windows_meta": [{"index": w["index"],
                              "test_start": str(w["test_start"]),
                              "test_end": str(w["test_end"])} for w in windows],
            "runs": {k: _df_to_records(df) for k, df in runs.items()},
        }
        if extra:
            data.update(extra)
        out_path.write_text(json.dumps(_jsonable(data), ensure_ascii=False, indent=2),
                            encoding="utf-8")

    def _run(name: str, seed: int, randomize: bool) -> pd.DataFrame:
        t = time.time()
        res = run_portfolio(panel, all_dates, a.top_n, a.slots, a.init_cash,
                            a.max_hold, sl, tp, randomize=randomize, seed=seed,
                            split_date=None, market_ok=None,
                            filter_mode="hold", random_mode=a.random_mode,
                            exclude=exclude)
        df = res["trades"]
        runs[name] = df
        print(f"  [{name}] trades={len(df)}  笔均={_pct(_avg(df))}  "
              f"耗时 {time.time() - t:.1f}s（累计 {time.time() - t0:.0f}s）", flush=True)
        _save()
        return df

    if "real" not in runs:
        _run("real", a.seed, False)
    real_trades = runs["real"]

    ctrls: list[pd.DataFrame] = []
    for k in range(a.random_control):
        name = f"ctrl_{k + 1}"
        if name not in runs:
            _run(name, a.seed + 1000 * (k + 1), True)
        ctrls.append(runs[name])

    # ── 全样本池化超额 + 逐窗超额表 ──
    pooled = excess_row(real_trades, ctrls, cal[0], cal[-1], min_trades=20)
    rows = window_excess_table(real_trades, ctrls, windows, min_trades=20)
    agg = aggregate_excess(rows)

    print("\n=== 全样本池化超额（真实 vs universe 对照）===")
    print(f"  真实笔均 = {_pct(pooled['real_avg'])}    "
          f"对照笔均 = {_pct(pooled['ctrl_mean'])}（std {_pct(pooled['ctrl_std'])}，"
          f"{pooled['n_ctrl_avg']} 个对照）")
    print(f"  超额 = {_pct(pooled['excess'])}   z = {_num(pooled['z'])}   "
          f"方向 {_direction(pooled)}   真实笔数 = {pooled['n_real']}")
    print(f"  口径：top_n={a.top_n} slots={a.slots} init_cash={a.init_cash:.0f} "
          f"hold<={a.max_hold} 止损{sl} 止盈{tp} preset={a.preset} score={a.score} "
          f"random_mode={a.random_mode} exclude_high_vr={a.exclude_high_vr}")
    print()
    print(format_excess_table(rows, agg))

    elapsed = round(time.time() - t0, 1)
    print(f"\n总耗时 {elapsed}s")

    if out_path is not None:
        _save({
            "run_summary": {k: {"n_trades": len(df), "avg_ret": _avg(df)}
                            for k, df in runs.items()},
            "pooled": pooled,
            "windows": rows,
            "aggregate": agg,
            "elapsed_sec": elapsed,
        })
        print(f"JSON → {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
