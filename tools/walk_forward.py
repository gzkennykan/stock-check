# -*- coding: utf-8 -*-
"""
Walk-forward（滚动重估）验证器 —— CLI 编排层。

把「一刀切样本内/外」升级为「多期滚动样本外」：
    对每个窗口 → 在 train 段用 8 个候选参数分别回测、选出 train 最优 →
    同一组参数在 test 段评估 → 逐窗汇总 + 与全样本结论对照。

关键设计（与纯逻辑层 `backtest/walk_forward.py` 配套）
------------------------------------------------------
1. **按交易日切窗**：`make_windows(cal, train, test, step)`，`cal` = 全库交易日升序去重。
   绝不用自然日比较（`--split-date` 那套已废弃）。
2. 🔴 **`prepare_daily` 的锚点一致性**：`backtest/daily_engine.py:82` 用**传入 df 的最后一根**
   取锚点 `f_L` 反算 `raw_*` 与 `limit_up/limit_down`。若按窗口切片再 prepare，
   同一根 K 线在不同窗口会得到不同的涨跌停取整 → 不一致且有前视风险。
   → 本器**对每只股票只在全历史上 `prepare_daily` 一次**，之后**始终把全历史 df 传给
   `backtest_daily`**（其内部再 prepare 是幂等的），只用 `mask_signals` 把信号限制在窗内。
   这样所有窗口共用同一锚点。
3. **必须切行情 df、不能只切 trades**：信号用 `mask_signals` 在**信号日**上限窗，
   成交用 `trades_in_span` 在 **`buy_date`** 上限窗 —— warmup/train 段的成交不计入 test 业绩。
4. **指标口径**：夏普/IR 一律走 `analysis.metrics.compute_sharpe` / `compute_information_ratio`，
   禁止手写。基准取不到时 IR 置 `None` 并打印原因（**禁止静默 0**）。
5. **候选集只用小集合**（`presets` 6 个 / `variants` 8 个），绝不用 `sweep_daily_params`
   的 108 组网格（8 变体全市场已需 ~1149s，乘窗口数会爆炸）。

用法::

    # 只看窗口切分（不连库、不跑回测）
    python tools/walk_forward.py --dry-run --train 252 --test 63 --step 63
    # 小样本 smoke
    python tools/walk_forward.py --limit 30 --variant-set variants --json wf.json
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from analysis.metrics import compute_information_ratio, compute_sharpe  # noqa: E402
from analysis.significance import CANONICAL_ALPHA, DECISION_MODE
from backtest.daily_engine import DailyConfig, backtest_daily, prepare_daily, summarize  # noqa: E402
from backtest.walk_forward import (  # noqa: E402
    aggregate_windows, make_windows, mask_signals, permutation_z,
    select_best_params, trades_in_span,
)

# ── 候选参数集（小集合，禁止用 108 组网格）──────────────────────────────
# pullback：与 tools/alpha_screen.py:133-142 的 8 个 VARIANTS 同参数（重建为 dict）。
PULLBACK_VARIANTS = {
    "shrink_base":    {"prev_min": 0.03, "cur_lo": -0.02, "cur_hi": 0.00, "vol_max": 0.9},
    "shrink_prev02":  {"prev_min": 0.02, "cur_lo": -0.02, "cur_hi": 0.00, "vol_max": 0.9},
    "shrink_prev05":  {"prev_min": 0.05, "cur_lo": -0.02, "cur_hi": 0.00, "vol_max": 0.9},
    "shrink_deep":    {"prev_min": 0.03, "cur_lo": -0.03, "cur_hi": 0.00, "vol_max": 0.9},
    "shrink_allowup": {"prev_min": 0.03, "cur_lo": -0.02, "cur_hi": 0.01, "vol_max": 0.9},
    "shrink_vol08":   {"prev_min": 0.03, "cur_lo": -0.02, "cur_hi": 0.00, "vol_max": 0.8},
    "shrink_vol10":   {"prev_min": 0.03, "cur_lo": -0.02, "cur_hi": 0.00, "vol_max": 1.0},
    "shrink_novol":   {"prev_min": 0.03, "cur_lo": -0.02, "cur_hi": 0.00, "vol_max": None},
}
# momentum：小集合（4 个）
MOMENTUM_VARIANTS = {
    "mom_base":   {"min_gain": 0.02, "max_gain": 0.07, "vol_mult": 1.5},
    "mom_gain03": {"min_gain": 0.03, "max_gain": 0.07, "vol_mult": 1.5},
    "mom_vol20":  {"min_gain": 0.02, "max_gain": 0.07, "vol_mult": 2.0},
    "mom_abovema": {"min_gain": 0.02, "max_gain": 0.07, "vol_mult": 1.5,
                    "require_above_ma": True},
}
MOMENTUM_PRESETS = {
    "mom_base": dict(MOMENTUM_VARIANTS["mom_base"]),
    "mom_vol20": dict(MOMENTUM_VARIANTS["mom_vol20"]),
}


def build_variant_grid(strategy: str, variant_set: str) -> dict:
    """构造候选参数网格（仅 presets / variants 两个小集合）。"""
    if strategy == "pullback":
        from strategies import daily_pullback as S
        if variant_set == "presets":
            return {k: dict(v) for k, v in S.PRESETS.items()}
        return {k: dict(v) for k, v in PULLBACK_VARIANTS.items()}
    if variant_set == "presets":
        return {k: dict(v) for k, v in MOMENTUM_PRESETS.items()}
    return {k: dict(v) for k, v in MOMENTUM_VARIANTS.items()}


def _signal_fn(strategy: str):
    if strategy == "pullback":
        from strategies.daily_pullback import generate_signals
    else:
        from strategies.daily_momentum import generate_signals
    return generate_signals


def _as_date_list(series) -> list:
    return list(pd.to_datetime(series).dt.date)


def _window_ir(trades: pd.DataFrame, benchmark_returns, te_s, te_e,
               init_cash: float):
    """窗口 IR：策略日收益（按卖出日汇总 pnl）对齐基准日收益后走公共入口。

    取不到基准或对齐后样本 < 2 → ``None``（由调用方说明原因，不静默置 0）。
    """
    if benchmark_returns is None or len(benchmark_returns) < 2 or len(trades) == 0:
        return None
    lo, hi = pd.Timestamp(te_s), pd.Timestamp(te_e)
    bm = benchmark_returns[(benchmark_returns.index >= lo) & (benchmark_returns.index <= hi)]
    if len(bm) < 2:
        return None
    # 🔴 策略必须是**逐日**序列（无成交日填 0）：只按卖出日建稀疏序列会让跟踪误差
    #    退化到近零 → IR 爆表（实测曾出现 -2019）。这对齐基准的每个交易日。
    strat = pd.Series(0.0, index=bm.index)
    sell = pd.to_datetime(trades["sell_date"]).dt.normalize()
    pnl_by_day = trades.groupby(sell)["pnl"].sum() / float(init_cash)
    strat = strat.add(pnl_by_day.reindex(bm.index, fill_value=0.0), fill_value=0.0)
    ir, _ = compute_information_ratio(strat, bm)
    return ir


def _permute_window(per_symbol: dict, names: dict, best, gen, cfg, te_s, te_e,
                    permute: int, seed: int, init_cash: float) -> list:
    """同一窗内的随机对照：同数量、同时段的随机信号，返回 null 单笔净收益序列。"""
    rng = np.random.default_rng(seed)
    counts = {}
    for sym, st in per_symbol.items():
        counts[sym] = int(mask_signals(st["sigs"][best], st["days"], te_s, te_e).sum())
    nulls = []
    for _ in range(permute):
        pnl, n = 0.0, 0
        for sym, st in per_symbol.items():
            k = counts[sym]
            if k <= 0:
                continue
            days = st["days"]
            pool = [i for i, d in enumerate(days) if te_s <= d <= te_e]
            k = min(k, len(pool))
            if k <= 0:
                continue
            rsig = np.zeros(len(days), dtype=bool)
            rsig[rng.choice(pool, size=k, replace=False)] = True
            r = backtest_daily(st["prep"], rsig, symbol=sym, name=names.get(sym), cfg=cfg)
            t = trades_in_span(r["trades"], te_s, te_e)
            if len(t):
                pnl += float(t["pnl"].sum())
                n += len(t)
        nulls.append((pnl / n / init_cash) if n else 0.0)
    return nulls


def run_walk_forward(book: dict, names: dict, strategy: str, variant_grid: dict,
                     cfg: DailyConfig, train_len: int, test_len: int, step: int,
                     warmup: int = 120, benchmark_returns=None, permute: int = 0,
                     seed: int = 42) -> dict:
    """纯编排（无 DB 依赖，供测试直接调用）。

    :param book: ``{symbol: DataFrame}``（含 trade_date/open/high/low/close/volume/factor）。
    :param names: ``{symbol: name}``（涨跌停 ST 档位判定）。
    :param variant_grid: ``{参数标识: params}``。
    :param cfg: ``DailyConfig``。
    :param benchmark_returns: 基准日收益 ``pd.Series``（DatetimeIndex）或 None。
    """
    gen = _signal_fn(strategy)

    cal = sorted({d for g in book.values() for d in _as_date_list(g["trade_date"])})
    windows = make_windows(cal, train_len, test_len, step)

    # ── 全历史 prepare 一次 + 预计算各变体信号（信号本身与成本/窗口无关）──
    per_symbol = {}
    for sym, g in book.items():
        g = g.sort_values("trade_date").reset_index(drop=True)
        days = _as_date_list(g["trade_date"])
        prep = prepare_daily(g, sym, names.get(sym))   # 🔴 只此一次（全历史锚点）
        sigs = {v: gen(g, params) for v, params in variant_grid.items()}
        per_symbol[sym] = {"days": days, "prep": prep, "sigs": sigs}

    window_results = []
    for w in windows:
        tr_s, tr_e = w["train_start"], w["train_end"]
        te_s, te_e = w["test_start"], w["test_end"]

        # ── train：逐变体回测，选出 train 最优 ──
        train_scores: dict = {}
        for v in variant_grid:
            frames = []
            for sym, st in per_symbol.items():
                sig = mask_signals(st["sigs"][v], st["days"], tr_s, tr_e)
                if not sig.any():
                    continue
                r = backtest_daily(st["prep"], sig, symbol=sym,
                                   name=names.get(sym), cfg=cfg)
                t = trades_in_span(r["trades"], tr_s, tr_e)
                if len(t):
                    frames.append(t)
            if frames:
                tr = pd.concat(frames, ignore_index=True)
                m = summarize([{"trades": tr, "cfg": cfg, "open_position": None}],
                              cfg.init_cash)
                train_scores[v] = m.get("net_per_trade")
            else:
                train_scores[v] = None

        scored = {k: (val if val is not None else -np.inf)
                  for k, val in train_scores.items()}
        best = select_best_params(scored, maximize=True)

        # ── test：用 train 选中的参数，只看 test 段的成交 ──
        frames = []
        for sym, st in per_symbol.items():
            sig = mask_signals(st["sigs"][best], st["days"], te_s, te_e)
            if not sig.any():
                continue
            r = backtest_daily(st["prep"], sig, symbol=sym,
                               name=names.get(sym), cfg=cfg)
            t = trades_in_span(r["trades"], te_s, te_e)
            if len(t):
                frames.append(t)
        trades = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
        n_test = int(len(trades))

        net_per_trade = None
        sharpe = None
        if n_test:
            m = summarize([{"trades": trades, "cfg": cfg, "open_position": None}],
                          cfg.init_cash)
            net_per_trade = m.get("net_per_trade")
            sharpe = compute_sharpe(trades["ret"].to_numpy(dtype=float))

        ir = _window_ir(trades, benchmark_returns, te_s, te_e, cfg.init_cash)

        perm_z = perm_better = None
        if permute > 0 and n_test and net_per_trade is not None:
            nulls = _permute_window(per_symbol, names, best, gen, cfg,
                                    te_s, te_e, permute, seed + w["index"],
                                    cfg.init_cash)
            perm_z, perm_better = permutation_z(net_per_trade, nulls)

        window_results.append({
            "index": w["index"],
            "train_start": tr_s, "train_end": tr_e,
            "test_start": te_s, "test_end": te_e,
            "train_net_per_trade": train_scores.get(best),
            "best_params": best,
            "n_test_trades": n_test,
            "net_per_trade": net_per_trade,
            "sharpe": sharpe,
            "ir": ir,
            "perm_z": perm_z, "perm_better": perm_better,
        })

    return {
        "strategy": strategy,
        "n_symbols": len(book),
        "n_windows": len(windows),
        "train_len": train_len, "test_len": test_len, "step": step,
        "warmup": warmup,
        "params_grid": list(variant_grid),
        "benchmark_available": bool(benchmark_returns is not None
                                    and len(benchmark_returns) > 0),
        "windows": window_results,
        "aggregate": aggregate_windows(window_results),
    }


# ────────────────────────── 取数 / 输出 ──────────────────────────

def _open_db(db_path):
    """返回 ``(con, should_close)``。默认路径走 ``data.database.get_connection``。"""
    from config import DB_PATH
    if str(db_path) == str(DB_PATH):
        from data.database import get_connection
        last = None
        for _ in range(2):                     # 库被独占时重试一次
            try:
                return get_connection(), False
            except Exception as e:             # IOException / WinError 32
                last = e
        raise SystemExit(f"[error] 打开数据库失败（应用可能正在占用）: {last}")
    import duckdb
    p = Path(db_path)
    if not p.exists():
        raise SystemExit(f"[error] 数据库不存在: {p}")
    return duckdb.connect(str(p), read_only=True), True


def _benchmark_returns(a):
    """返回 ``(daily_returns|None, note)``。默认走 ``data.database.get_index_kline``。"""
    if a.benchmark in ("", "none", "None"):
        return None, "--benchmark 关闭 → IR 置 None"
    try:
        from data.database import get_index_kline, resolve_index_symbol
        sym = resolve_index_symbol(a.benchmark)
        df = get_index_kline(sym)
        if df is None or df.empty:
            return None, f"index_daily 无 {sym} 数据 → IR 置 None"
        s = df["close"].astype(float).sort_index()
        returns = s.pct_change().dropna()
        if len(returns) < 2:
            return None, f"{sym} 基准样本 < 2 → IR 置 None"
        return returns, f"基准 {sym}（{len(returns)} 个交易日收益）"
    except Exception as e:                     # 取不到基准绝不静默置 0
        return None, f"基准取数失败({type(e).__name__}: {e}) → IR 置 None"


def _dry_run_calendar() -> list:
    """--dry-run 用的合成交易日历（不连库、不影响真实数据）。"""
    return [d.date() for d in pd.bdate_range("2021-08-02", periods=1300)]


def _fmt_day(d) -> str:
    return str(d)


def _print_windows(cal: list, windows: list, a) -> None:
    print(f"[dry-run] 合成交易日历 {len(cal)} 天 "
          f"（{_fmt_day(cal[0])} ~ {_fmt_day(cal[-1])}）")
    print(f"[dry-run] train={a.train} test={a.test} step={a.step} → "
          f"完整窗口 {len(windows)} 个")
    if not windows:
        print("[dry-run] 没有任何完整窗口（test 不足 test_len 会被整窗丢弃）")
        return
    print(f"{'#':>3}  {'train':<23}  {'test':<23}  gap")
    for w in windows:
        tr = f"{_fmt_day(w['train_start'])}~{_fmt_day(w['train_end'])}"
        te = f"{_fmt_day(w['test_start'])}~{_fmt_day(w['test_end'])}"
        print(f"{w['index']:>3}  {tr:<23}  {te:<23}")
    # 未被任何 test 段覆盖的交易日 = train-only 头部 + 尾部 +（step > test_len 时的窗间空档）
    covered = set()
    for w in windows:
        covered.update(d for d in cal if w["test_start"] <= d <= w["test_end"])
    gap = [d for d in cal if d not in covered]
    tail = "（step > test_len 时含窗间空档）" if a.step > a.test else ""
    print(f"[dry-run] 未被任何 test 段覆盖的交易日：{len(gap)} 天{tail}")


def _to_jsonable(obj):
    if isinstance(obj, dict):
        return {str(k): _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_jsonable(v) for v in obj]
    if isinstance(obj, (pd.Timestamp,)):
        return obj.isoformat()
    if hasattr(obj, "isoformat"):           # datetime.date / datetime
        return obj.isoformat()
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating,)):
        return float(obj)
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    return obj


def _print_report(res: dict, a, bm_note: str) -> None:
    agg = res["aggregate"]
    print("\n" + "=" * 100)
    print(f"Walk-forward 结果（策略={res['strategy']}  股票数={res['n_symbols']}  "
          f"窗口数={res['n_windows']}  候选={len(res['params_grid'])}  持仓<={a.max_hold}日）")
    print("=" * 100)
    print(f"{'#':>3}  {'test 段':<23}  {'选中':<16}  {'笔数':>5}  "
          f"{'单笔净':>10}  {'sharpe':>8}  {'IR':>8}")
    for w in res["windows"]:
        te = f"{w['test_start']}~{w['test_end']}"
        npt = f"{w['net_per_trade']:+.4%}" if w["net_per_trade"] is not None else "  n/a"
        sh = f"{w['sharpe']:+.2f}" if w["sharpe"] is not None else "  n/a"
        ir = f"{w['ir']:+.2f}" if w["ir"] is not None else "  n/a"
        print(f"{w['index']:>3}  {te:<23}  {str(w['best_params']):<16}  "
              f"{w['n_test_trades']:>5}  {npt:>10}  {sh:>8}  {ir:>8}")

    print("\n--- 汇总 ---")
    print(f"  窗口数            : {agg['n_windows']}")
    print(f"  OOS 为正窗口占比  : "
          + (f"{agg['oos_positive_fraction']:.1%}" if agg["oos_positive_fraction"] is not None else "n/a"))
    for k, label in (("net_per_trade_mean", "单笔净 均值"),
                     ("net_per_trade_median", "单笔净 中位"),
                     ("net_per_trade_min", "单笔净 最小"),
                     ("net_per_trade_max", "单笔净 最大")):
        v = agg[k]
        print(f"  {label:<17}: " + (f"{v:+.4%}" if v is not None else "n/a"))
    print(f"  per-window sharpe 中位 : "
          + (f"{agg['sharpe_median']:+.3f}" if agg["sharpe_median"] is not None else "n/a"))
    print(f"  per-window IR 中位     : "
          + (f"{agg['ir_median']:+.3f}" if agg["ir_median"] is not None else "n/a"))
    print(f"  参数胜出分布      : {agg['param_wins']}  → 最常胜出 {agg['top_param']}")
    print(f"  基准说明          : {bm_note}")

    print("\n=== 与全样本结论对照 ===")
    _a = CANONICAL_ALPHA
    print(f"  全样本（组合层 {DECISION_MODE} 对照）alpha = "
          f"{_a['per_trade'] * 100:+.4f}%/笔，z = {_a['z']:+.2f}（{_a['better']}）")
    print(f"  出处：{_a['source']}")
    if agg["n_windows"] and agg["net_per_trade_median"] is not None:
        print(f"  本验证 OOS：窗口 {agg['n_windows']} 个，正窗占比 "
              f"{agg['oos_positive_fraction']:.0%}，单笔净中位 "
              f"{agg['net_per_trade_median']:+.4%}（均值 {agg['net_per_trade_mean']:+.4%}）")
        if agg["n_windows"] < 3 or len(res["params_grid"]) < 2:
            print("  ⚠️ 样本不足，未形成结论（窗口/候选过少）")
    else:
        print("  本验证样本不足，未形成结论")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Walk-forward 滚动重估验证器")
    ap.add_argument("--strategy", default="pullback", choices=["pullback", "momentum"])
    ap.add_argument("--train", type=int, default=252, help="train 段交易日数")
    ap.add_argument("--test", type=int, default=63, help="test 段交易日数")
    ap.add_argument("--step", type=int, default=63, help="窗口推进步长（交易日）")
    ap.add_argument("--max-hold", type=int, default=20)
    ap.add_argument("--stop-loss", type=float, default=0.0, help="0=关闭")
    ap.add_argument("--take-profit", type=float, default=0.0, help="0=关闭")
    ap.add_argument("--warmup", type=int, default=120, help="信号回看 warmup 交易日数（预留）")
    ap.add_argument("--variant-set", default="variants", choices=["presets", "variants"])
    ap.add_argument("--limit", type=int, default=300, help="只取前 N 只股票（0=全部，用于 smoke）")
    ap.add_argument("--min-amount", type=float, default=2e7)
    ap.add_argument("--permute", type=int, default=0, help="每窗置换次数（0=关闭）")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--json", default="", help="机器可读输出路径")
    ap.add_argument("--db", default=str(Path(ROOT) / "data_cache" / "stock_system.duckdb"))
    ap.add_argument("--benchmark", default="000300")
    ap.add_argument("--init-cash", type=float, default=1_000_000)
    ap.add_argument("--include-st", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="只做窗口切分与打印，不连库/不跑回测")
    a = ap.parse_args(argv)

    if a.dry_run:
        cal = _dry_run_calendar()
        _print_windows(cal, make_windows(cal, a.train, a.test, a.step), a)
        return 0

    from backtest.daily_data import load_book, load_names

    t0 = time.time()
    con, should_close = _open_db(a.db)
    try:
        names = load_names(con)
        book = load_book(con, a.min_amount, not a.include_st, names)
    finally:
        if should_close:
            con.close()

    if a.limit and a.limit > 0 and len(book) > a.limit:
        keys = sorted(book)[:a.limit]          # 前 N 只（确定性）
        book = {k: book[k] for k in keys}
    print(f"实跑 {len(book)} 只（t0 +{time.time()-t0:.0f}s）")

    bm_ret, bm_note = _benchmark_returns(a)
    grid = build_variant_grid(a.strategy, a.variant_set)
    cfg = DailyConfig(init_cash=a.init_cash, max_hold_days=a.max_hold,
                      stop_loss=(a.stop_loss if a.stop_loss > 0 else None),
                      take_profit=(a.take_profit if a.take_profit > 0 else None))

    res = run_walk_forward(book, names, a.strategy, grid, cfg,
                           a.train, a.test, a.step, warmup=a.warmup,
                           benchmark_returns=bm_ret, permute=a.permute, seed=a.seed)
    res["benchmark_note"] = bm_note
    res["elapsed_sec"] = round(time.time() - t0, 1)
    _print_report(res, a, bm_note)

    if a.json:
        out = Path(a.json)
        out.write_text(json.dumps(_to_jsonable(res), ensure_ascii=False, indent=2),
                       encoding="utf-8")
        print(f"\nJSON → {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
