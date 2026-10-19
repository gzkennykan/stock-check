"""
组合层回测：每天从全市场信号里按打分取前 N 只，等权分散、真实仓位约束。

为什么必须有这一层
------------------
逐股回测（tools/run_daily_backtest.py）有两个不现实之处：
  1. 每笔交易都假设投入**全部本金**（100 万）—— 实际不可能
  2. 全市场每天 27（中位）~54（均值）个信号，最多 1201 个 —— 手动下单接不过来

本脚本按「信号推送 + 人工下单」的真实形态建模：
  - 每天收盘后产生信号 → 次日开盘下单
  - 每天最多新开 N 笔（--top-n，默认 5），按打分排序截断
  - 资金等权分配到每个持仓位（--slots 个仓位），不是每笔满仓
  - 持有到 止盈/止损/最长天数

打分模式（只用信号日及之前的信息）
----------------------------------
  vol_asc     量比升序（缩得越厉害越优先）—— 洗盘越干净
  prev_desc   前日涨幅降序（涨得越猛越优先）
  composite   复合：z(前日涨幅) − z(量比)
  random      随机（置换检验的对照组）

判据依然是置换检验：--random-control N 次，比较组合年化/总收益的 z 分数。

用法:
    python tools/portfolio_backtest.py --top-n 5 --slots 20 --max-hold 20
    python tools/portfolio_backtest.py --top-n 5 --score composite --random-control 5
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import duckdb
import numpy as np
import pandas as pd

from analysis.significance import (
    control_label,
    decision_banner,
    format_z_line,
)
from backtest.daily_data import load_book, load_names
from backtest.minute_model import buy_cost, lot_size, sell_cost
from config import TRADING_DAYS_PER_YEAR
from strategies.daily_pullback import (
    PRESETS,
    compute_features,
    generate_signals,
)

DAILY_DB = ROOT / "data_cache" / "stock_system.duckdb"
SLIPPAGE = 0.001

__all__ = ["SCORERS", "build_panel", "compute_lhb_exclusion", "compute_vr_exclusion",
           "metrics", "run_portfolio", "write_artifact_meta"]


def _expand_z(x) -> np.ndarray:
    """只用**过去**数据做标准化（expanding 窗口，shift(1) 严格排除当日）。

    🔴 初版用全样本 mean/std 是未来函数：把日后才知道的分布中心喂给了当天的打分，
       而打分又决定选哪只股 —— 典型的信息泄漏。
    """
    s = pd.Series(np.asarray(x, dtype=float))
    mu = s.shift(1).expanding(min_periods=20).mean().to_numpy()
    sd = s.shift(1).expanding(min_periods=20).std().to_numpy()
    out = np.full(len(s), -np.inf)
    ok = np.isfinite(mu) & np.isfinite(sd) & (sd > 0) & np.isfinite(s.to_numpy())
    out[ok] = (s.to_numpy()[ok] - mu[ok]) / sd[ok]
    return out


def _mask(s: np.ndarray, sig: np.ndarray) -> np.ndarray:
    """把非信号位置成 -inf，并清掉 NaN。"""
    s = np.asarray(s, dtype=float).copy()
    s[~np.isfinite(s)] = -np.inf
    return np.where(sig, s, -np.inf)


def score_vol_asc(f, sig):
    """量比升序（缩量越明显分越高）。"""
    return _mask(-f["vol_ratio"].to_numpy(dtype=float), sig)


def score_prev_desc(f, sig):
    """前日涨幅降序（涨得越猛越优先）。"""
    return _mask(f["prev_gain"].to_numpy(dtype=float), sig)


def score_composite(f, sig):
    """复合：z(前日涨幅) − z(量比)，z 只用历史数据算。"""
    with np.errstate(invalid="ignore"):
        s = (_expand_z(f["prev_gain"].to_numpy(dtype=float))
             - _expand_z(f["vol_ratio"].to_numpy(dtype=float)))
    return _mask(s, sig)


def score_vol_log(f, sig):
    """量比原始倒数取对数，不做 z 标准化（避免小样本失真）。"""
    with np.errstate(invalid="ignore", divide="ignore"):
        s = -np.log(f["vol_ratio"].to_numpy(dtype=float))
    return _mask(s, sig)


SCORERS = {
    "vol_asc": score_vol_asc,
    "prev_desc": score_prev_desc,
    "composite": score_composite,
    "vol_log": score_vol_log,
}


def build_panel(book: dict, params: dict, scorer) -> dict:
    """预处理：给每只股票算出信号分数，并建 (symbol, date) -> 行号 的索引。"""
    panel = {}
    for sym, g in book.items():
        f = compute_features(g, params)
        sig = generate_signals(g, params)
        sc = scorer(f, sig)
        dts = pd.to_datetime(g["trade_date"]).to_numpy("datetime64[ns]")
        panel[sym] = {
            "dates": dts,
            "pos": {d: i for i, d in enumerate(dts)},
            "open": g["open"].to_numpy(float),
            "high": g["high"].to_numpy(float),
            "low": g["low"].to_numpy(float),
            "close": g["close"].to_numpy(float),
            "volume": g["volume"].to_numpy(float),
            "score": sc,
            "sig": sig,
        }
    return panel


def compute_vr_exclusion(panel: dict, all_dates, *, frac: float = 0.20,
                         min_xs: int = 500) -> dict[str, np.ndarray]:
    """按**当日截面**剔除量比最高的 ``frac`` 比例，返回逐股逐行的布尔掩码。

    量比 ``vr = volume / rolling_mean(volume, 20)``，滚动窗口**含当日**（不 shift）：
    当日成交量收盘后就已知，而调仓是**次日开盘**，所以合法、无前视 —— 用 ``shift(1)``
    反而会丢掉最新一日的信息。

    截面口径：同一天所有「有 vr」的股票一起取 ``1-frac`` 分位，``vr > 分位`` 记为 True
    （当日剔除）。当日有效样本数 ``< min_xs`` 时不判定（全 False），避免小样本把整池砍掉。

    :param panel: ``build_panel`` 的产物（需含 ``dates`` / ``volume``）。
    :param all_dates: 全市场交易日数组（升序，``datetime64[ns]``）。
    :param frac: 每日剔除比例；``<=0`` 表示关闭（返回全 False，与改造前等价）。
    :param min_xs: 截面最小有效样本数，不足则当日不过滤。
    :return: ``{symbol: bool ndarray}``，与 ``panel[symbol]["dates"]`` **逐行对齐**。
    """
    out = {sym: np.zeros(len(p["dates"]), dtype=bool) for sym, p in panel.items()}
    if not frac or frac <= 0:
        return out                            # 默认行为：一位不剔

    all_dates = np.asarray(all_dates, dtype="datetime64[ns]")
    n_days = len(all_dates)

    vr_parts, day_parts = [], []
    for p in panel.values():
        v = np.asarray(p["volume"], dtype=float)
        n = len(v)
        if n == 0:
            continue
        m = pd.Series(v).rolling(20, min_periods=20).mean().to_numpy(float)
        with np.errstate(invalid="ignore", divide="ignore"):
            vr = v / m
        vr[~np.isfinite(vr)] = np.nan
        vr_parts.append(vr)
        day_parts.append(np.searchsorted(all_dates, np.asarray(p["dates"])))
    if not vr_parts:
        return out

    flat = np.concatenate(vr_parts)
    day = np.concatenate(day_parts).astype(np.int64)
    keep = np.isfinite(flat) & (day >= 0) & (day < n_days)
    rows = np.flatnonzero(keep)               # 扁平下标（= 逐段拼接后的行号）
    day_k = day[rows]
    vr_k = flat[rows]

    order = np.argsort(day_k, kind="stable")
    rows_s, day_s, vr_s = rows[order], day_k[order], vr_k[order]
    starts = np.searchsorted(day_s, np.arange(n_days), side="left")
    ends = np.searchsorted(day_s, np.arange(n_days), side="right")

    flagged = np.zeros(len(flat), dtype=bool)
    for d in range(n_days):
        lo, hi = int(starts[d]), int(ends[d])
        if hi - lo < max(int(min_xs), 1):     # 样本不足（含空截面）：当日不判定
            continue
        q = np.quantile(vr_s[lo:hi], 1.0 - frac)
        seg = vr_s[lo:hi]
        flagged[rows_s[lo:hi][seg > q]] = True

    off = 0
    for sym, p in panel.items():
        n = len(p["dates"])
        out[sym] = flagged[off:off + n]
        off += n
    return out


def compute_lhb_exclusion(con, panel: dict, *, days: int = 30) -> dict[str, np.ndarray]:
    """按「近 N 个自然日内上过龙虎榜」生成逐股逐行剔除掩码。

    依据 `docs/lhb_event_2026-10-19.md`：上榜后 5 日超额 **-1.37%**、20 日 **-3.80%**，
    6/6 年全负、流动性匹配后仍有 -1.10%；重复上榜更差。

    信号时点：T 日收盘后公布 ⇒ 最早 **T+1 开盘**可交易。因此把「信号日 d 落在
    [T, T+days] 内」的行全部标记 True（对应买入日 T+1 .. T+days+1）。

    :param con: duckdb 连接（只读即可）
    :param panel: ``build_panel`` 的产物（需含 ``dates``）
    :param days: 窗口长度（自然日）；``<=0`` 表示关闭（全 False，与改造前等价）
    :return: ``{symbol: bool ndarray}``，与 ``panel[symbol]["dates"]`` 逐行对齐
    """
    out = {sym: np.zeros(len(p["dates"]), dtype=bool) for sym, p in panel.items()}
    if days is None or days <= 0:
        return out

    lhb = con.execute("SELECT DISTINCT symbol, trade_date FROM lhb_daily").fetchdf()
    if lhb.empty:
        return out
    ev = {s: np.sort(g.to_numpy()).astype("datetime64[D]")
          for s, g in lhb.groupby("symbol")["trade_date"]}
    win = np.timedelta64(int(days), "D")

    for sym, p in panel.items():
        e = ev.get(sym)
        if e is None or e.size == 0:
            continue
        d = np.asarray(p["dates"]).astype("datetime64[D]")
        idx = np.searchsorted(e, d, side="right") - 1     # 最近一次「<= d」的上榜日
        has = idx >= 0
        if not has.any():
            continue
        last = e[np.clip(idx, 0, None)]
        out[sym] = has & ((d - last) <= win)
    return out


def build_market_ok(panel: dict, all_dates, window: int = 20) -> np.ndarray:
    """构造全市场等权净值的 MA 过滤器（无未来函数）。

    用**当日收盘**算出的市场状态，去决定**次日开盘**是否开新仓 —— 合法。
    每日市场收益 = 当日所有有行情股票的日收益率等权平均（不做加权，避免
    大市值股主导；我们买的就是一篮子小票，等权才对得上）。

    返回 bool 数组，长度 = len(all_dates)，True 表示「市场在 MA 之上，可开仓」。
    """
    n = len(all_dates)
    date_pos = {d: i for i, d in enumerate(all_dates)}
    sret = np.zeros(n)
    cnt = np.zeros(n)
    for p in panel.values():
        c = p["close"]
        if len(c) < 2:
            continue
        idx = np.fromiter((date_pos[x] for x in p["dates"]), dtype=np.int64,
                          count=len(p["dates"]))
        r = np.empty(len(c))
        r[0] = np.nan
        r[1:] = c[1:] / np.where(c[:-1] > 0, c[:-1], np.nan) - 1.0
        ok = np.isfinite(r)
        np.add.at(sret, idx[ok], r[ok])
        np.add.at(cnt, idx[ok], 1.0)
    with np.errstate(invalid="ignore", divide="ignore"):
        mret = np.where(cnt > 0, sret / np.where(cnt > 0, cnt, 1.0), 0.0)
    net = np.cumprod(1.0 + mret)
    ma = pd.Series(net).rolling(window, min_periods=window).mean().to_numpy(float)
    return net > ma


def run_portfolio(panel: dict, all_dates, top_n: int, slots: int,
                  init_cash: float, max_hold: int,
                  stop_loss: float | None, take_profit: float | None,
                  slippage: float = SLIPPAGE,
                  randomize: bool = False, seed: int = 0,
                  split_date=None, market_ok=None,
                  filter_mode: str = "hold",
                  random_mode: str = "shuffle",
                  exclude: dict[str, np.ndarray] | None = None) -> dict:
    """组合层回测。

    slots:      最大并发持仓数（资金被分成 slots 份，每份买一只）
    top_n:      每天最多新开几笔
    split_date: 若给定，只统计该日之后的交易（用于样本外）
    market_ok:  市场状态过滤器（bool 数组）。None=不过滤
    filter_mode:"hold"=不好时不新开仓但已有仓位照常持有到出场；
                "flat"=不好时连已有仓位一起清掉
    random_mode:"shuffle"=对照只打乱信号股顺序（测打分排序有无增量）；
                "universe"=对照改买全市场随机股（测信号本身有无 alpha）← 决定性
    exclude:    逐股逐行布尔掩码（``compute_vr_exclusion`` 的产物）。为 True 的行
                表示「该股当日被剔出 universe」→ **只禁止在次日新开仓**，不影响已有
                持仓的止损/止盈/到期出场。``None`` 与改造前逐位等价。
    """
    rng = np.random.default_rng(seed)
    syms = list(panel)
    prev_date_of = {d: all_dates[i - 1] for i, d in enumerate(all_dates) if i > 0}
    date_pos = {d: i for i, d in enumerate(all_dates)}

    cash = float(init_cash)
    pos: dict[str, dict] = {}          # symbol -> 持仓
    trades: list[dict] = []
    equity_curve: list[tuple] = []

    for di, d in enumerate(all_dates):
        d_prev = prev_date_of.get(d)

        # ── ① 先处理卖出 ──
        for sym in list(pos):
            p = panel[sym]
            i = p["pos"].get(d)
            if i is None:
                continue                       # 停牌：跳过当日
            h = pos[sym]
            hi, lo = p["high"][i], p["low"][i]
            reason = None
            # ⚠️ 必须用【前一交易日收盘】的市场状态来决定今日开盘是否清仓。
            # 用 market_ok[di] 是未来函数：di 的状态要等到今日收盘才知道，
            # 却拿来在今日开盘卖出，等于预知当日涨跌再逃顶 —— 收益是假的。
            mkt_prev = market_ok[di - 1] if (market_ok is not None and di > 0) else True
            if filter_mode == "flat" and market_ok is not None and not mkt_prev:
                px = p["open"][i]          # 昨日已确认市场转弱 → 今日开盘清掉
                reason = "mkt"
            elif stop_loss is not None and lo <= h["entry"] * (1 - stop_loss):
                px = h["entry"] * (1 - stop_loss)
                reason = "stop"
            elif take_profit is not None and hi >= h["entry"] * (1 + take_profit):
                px = h["entry"] * (1 + take_profit)
                reason = "tp"
            elif h["days"] >= max_hold:
                px = p["open"][i]
                reason = "time"
            if reason is None:
                h["days"] += 1
                continue

            px = round(min(px, p["open"][i]) if reason == "stop" else px, 2)
            sell_px = round(px * (1 - slippage), 2)
            gross = sell_px * h["shares"]
            cost = sell_cost(gross)
            cash += gross - cost
            trades.append({
                "symbol": sym, "buy_date": h["buy_date"], "sell_date": d,
                "buy_price": h["entry"], "sell_price": sell_px, "shares": h["shares"],
                "ret": sell_px / h["entry"] - 1.0,
                "pnl": (sell_px - h["entry"]) * h["shares"] - cost - h["buy_cost"],
                "hold_days": h["days"], "reason": reason,
            })
            del pos[sym]

        # ── ② 再处理买入：取上一交易日产生信号的股票 ──
        can_open = d_prev is not None and len(pos) < slots
        if can_open and market_ok is not None and not market_ok[date_pos[d_prev]]:
            can_open = False                # 市场在 MA 之下：不开新仓
        if can_open:
            cands = []
            for sym in syms:
                if sym in pos:
                    continue
                p = panel[sym]
                j = p["pos"].get(d_prev)
                if j is None:
                    continue
                s = p["score"][j]
                if not np.isfinite(s):
                    continue
                if exclude is not None and exclude[sym][j]:
                    continue                    # 当日被剔出 universe：不开新仓
                i = p["pos"].get(d)
                if i is None:
                    continue                    # 次日停牌，买不了
                cands.append((s, sym, i))

            # n_sig = 当天真实信号的只数，对照组必须买【同样多】只才公平
            n_sig = len(cands)
            if randomize and random_mode == "universe":
                # 决定性对照：同一天、同样数量，但买【全市场随机股】而非信号股。
                # 这才是「信号股 vs 随机股」的对比（测信号本身有没有 alpha）。
                pool = []
                for sym2 in syms:
                    if sym2 in pos:
                        continue
                    pp = panel[sym2]
                    if pp["pos"].get(d_prev) is None or pp["pos"].get(d) is None:
                        continue
                    if exclude is not None and exclude[sym2][pp["pos"][d_prev]]:
                        continue                # 对照也只在【同一 universe】里抽
                    pool.append((0.0, sym2, pp["pos"][d]))
                rng.shuffle(pool)
                cands = pool[:n_sig]
            elif randomize:
                # 对照：保持候选数量，但打乱打分顺序（只测「打分排序」有无增量）
                rng.shuffle(cands)
            else:
                cands.sort(key=lambda x: -x[0])

            room = min(top_n, slots - len(pos))
            for s, sym, i in cands[:room]:
                p = panel[sym]
                buy_px = round(p["open"][i] * (1 + slippage), 2)
                if buy_px <= 0:
                    continue
                budget = cash / max(slots - len(pos), 1)
                shares = lot_size(buy_px, budget)
                if shares <= 0:
                    continue
                gross = shares * buy_px
                c = buy_cost(gross)
                if gross + c > cash:
                    shares -= 100
                    if shares <= 0:
                        continue
                    gross = shares * buy_px
                    c = buy_cost(gross)
                cash -= gross + c
                pos[sym] = {"entry": buy_px, "shares": shares, "days": 0,
                            "buy_date": d, "buy_cost": c}

        # ── ③ 每日估值 ──
        mv = 0.0
        for sym, h in pos.items():
            p = panel[sym]
            i = p["pos"].get(d)
            px = p["close"][i] if i is not None else h["entry"]
            mv += px * h["shares"]
        equity_curve.append((d, cash + mv))

    t = pd.DataFrame(trades)
    if len(t) and split_date is not None:
        t = t[pd.to_datetime(t["buy_date"]) >= pd.Timestamp(split_date)].reset_index(drop=True)
    eq = pd.DataFrame(equity_curve, columns=["date", "equity"])
    return {"trades": t, "equity": eq, "final_cash": cash,
            "open_positions": len(pos)}


def metrics(res: dict, init_cash: float) -> dict:
    t, eq = res["trades"], res["equity"]
    if len(eq) < 2:
        return {"trades": 0}
    e = eq["equity"].to_numpy(float)
    days = len(e)
    total_ret = e[-1] / init_cash - 1.0
    cagr = (e[-1] / init_cash) ** (TRADING_DAYS_PER_YEAR / days) - 1.0 if e[-1] > 0 else np.nan
    peak = np.maximum.accumulate(e)
    mdd = float((e / peak - 1.0).min())
    return {
        "trades": len(t),
        "total_ret": round(float(total_ret), 4),
        "cagr": round(float(cagr), 4) if np.isfinite(cagr) else np.nan,
        "max_dd": round(mdd, 4),
        "calmar": round(float(cagr / abs(mdd)), 3) if mdd < 0 and np.isfinite(cagr) else np.nan,
        "final_equity": round(float(e[-1]), 2),
        "win_rate": round(float((t["pnl"] > 0).mean()), 4) if len(t) else np.nan,
        "avg_ret": round(float(t["ret"].mean()), 6) if len(t) else np.nan,
        "median_ret": round(float(t["ret"].median()), 6) if len(t) else np.nan,
        "avg_hold": round(float(t["hold_days"].mean()), 2) if len(t) else np.nan,
    }


def write_artifact_meta(csv_path, trades, config: dict, n_runs: int) -> Path:
    """在 ``csv_path`` 旁写 ``<名>.meta.json``，记录该产物的**配置口径**（自证新鲜度）。

    存在的理由：``backtest/_*.csv`` 每次运行覆盖，却不带任何配置信息 —— 一份陈旧
    CSV（实测 headline 69287 笔 vs 文件 70659 笔）无法自证是哪种 ``top_n/slots/...``
    跑出来的，极易误导后续分析。落盘时同步写 meta 即可让任何产物自证口径。

    :param csv_path: CSV 落盘路径；meta 写在其同目录、同名、后缀换成 ``.meta.json``。
    :param trades: 落盘用的 trades DataFrame（含 ``ret`` 列）。
    :param config: 配置戳键值（``top_n/slots/init_cash/preset/score/random_mode`` 等）。
    :param n_runs: 本次运行执行的回测次数。
    :return: meta 文件路径。
    """
    meta_path = Path(csv_path).with_suffix(".meta.json")
    meta = dict(config)
    if trades is not None and len(trades):
        ret = pd.to_numeric(trades["ret"], errors="coerce")
        meta["pooled_avg_ret"] = float(ret.mean()) if ret.notna().any() else None
    else:
        meta["pooled_avg_ret"] = None
    meta["n_trades"] = len(trades) if trades is not None else 0
    meta["n_runs"] = int(n_runs)
    meta["generated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2),
                         encoding="utf-8")
    return meta_path


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="0=全部")
    ap.add_argument("--min-amount", type=float, default=2e7)
    ap.add_argument("--preset", default="allowup", choices=list(PRESETS))
    ap.add_argument("--score", default="composite",
                    help="打分方式：" + "/".join(list(SCORERS) + ["random", "all"]))
    ap.add_argument("--top-n", type=int, default=5, help="每天最多新开几笔")
    ap.add_argument("--slots", type=int, default=20, help="最大并发持仓数")
    ap.add_argument("--init-cash", type=float, default=1_000_000)
    ap.add_argument("--max-hold", type=int, default=20)
    ap.add_argument("--stop-loss", type=float, default=0.10)
    ap.add_argument("--take-profit", type=float, default=0.20)
    ap.add_argument("--no-exit", action="store_true")
    ap.add_argument("--split-date", default="2025-01-01")
    ap.add_argument("--random-control", type=int, default=0)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--market-filter", type=int, default=0,
                    help="市场状态过滤：全市场等权净值 MA 窗口，0=不过滤（如 20/60）")
    ap.add_argument("--filter-mode", default="hold", choices=["hold", "flat"],
                    help="hold=市场转弱时只停开新仓；flat=连已有仓位一起清")
    ap.add_argument("--random-mode", default="shuffle", choices=["shuffle", "universe"],
                    help="shuffle=对照只打乱信号股顺序（测打分）；"
                         "universe=对照买全市场随机股（测信号本身，决定性）")
    a = ap.parse_args()

    # 置换对照口径随 --random-mode 变（见 analysis/significance.py）：
    #   shuffle   → score_rank：仍买信号股，只打乱排序 = 测打分排序有无增量
    #   universe  → universe  ：改买全市场随机股     = 测信号本身有无 alpha（唯一决策口径）
    ctrl_mode = "universe" if a.random_mode == "universe" else "score_rank"

    sl = None if (a.no_exit or a.stop_loss <= 0) else a.stop_loss
    tp = None if (a.no_exit or a.take_profit <= 0) else a.take_profit

    con = duckdb.connect(str(DAILY_DB), read_only=True)
    names = load_names(con)
    book = load_book(con, a.min_amount, True, names)
    con.close()
    if a.limit > 0 and len(book) > a.limit:
        rng = np.random.default_rng(a.seed)
        keys = sorted(book)
        book = {k: book[k] for k in [keys[i] for i in
                                     sorted(rng.choice(len(keys), a.limit, replace=False))]}

    params = dict(PRESETS[a.preset])

    # ── 打分方式对比：一次预处理，逐个跑 ──
    mode_list = (list(SCORERS) + ["random"]) if a.score == "all" else [a.score]
    panels = {}

    def get_panel(name: str):
        if name not in panels:
            fn = SCORERS["composite"] if name == "random" else SCORERS[name]
            t0 = time.time()
            panels[name] = build_panel(book, params, fn)
            print(f"[预处理] {name}: {time.time()-t0:.0f}s")
        return panels[name]

    market_ok = None       # 在首个 panel 就绪后填充
    all_dates = None
    results_table = []
    n_runs = 0             # 本次进程内实际执行的回测次数（写入产物 meta）

    for name in mode_list:
        panel = get_panel(name)
        if all_dates is None:
            all_dates = np.array(sorted({d for p in panel.values()
                                         for d in p["dates"]}), dtype="datetime64[ns]")
            print(f"标的 {len(panel)} 只，交易日 {len(all_dates)} 天")
            print(f"preset={a.preset} top_n={a.top_n} slots={a.slots} "
                  f"hold<={a.max_hold} 止损{sl} 止盈{tp}\n")
            if a.market_filter > 0:
                market_ok = build_market_ok(panel, all_dates, a.market_filter)
                print(f"[市场过滤] 全市场等权净值 MA{a.market_filter}  "
                      f"mode={a.filter_mode}  可开仓 {int(market_ok.sum())}/"
                      f"{len(market_ok)} 天 ({market_ok.mean():.1%})\n")

        def go(split=None, rnd=False, sd=a.seed,
               panel=panel, all_dates=all_dates, name=name, market_ok=market_ok):
            nonlocal n_runs
            n_runs += 1
            r = run_portfolio(panel, all_dates, a.top_n, a.slots, a.init_cash,
                              a.max_hold, sl, tp, randomize=(rnd or name == "random"),
                              seed=sd, split_date=split,
                              market_ok=market_ok, filter_mode=a.filter_mode,
                              random_mode=a.random_mode)
            return metrics(r, a.init_cash), r

        real, rr = go()
        m_out, _ = go(a.split_date)
        z = mu = sd_r = np.nan
        pct = ""
        if a.random_control > 0:
            vals = []
            for k in range(a.random_control):
                m, _ = go(rnd=True, sd=a.seed + 1000 * (k + 1))
                vals.append(m.get("avg_ret", np.nan))
            arr = np.array(vals, dtype=float)
            mu = float(arr.mean())
            sd_r = float(arr.std(ddof=1)) if len(arr) > 1 else 0.0
            v = float(real.get("avg_ret", np.nan))
            z = (v - mu) / sd_r if sd_r > 0 else np.nan
            pct = f"{int((arr < v).sum())}/{len(arr)}"
        results_table.append({
            "score": name, "trades": real.get("trades", 0),
            "avg_ret": real.get("avg_ret", np.nan),
            "out_avg_ret": m_out.get("avg_ret", np.nan),
            "total_ret": real.get("total_ret", np.nan),
            "cagr": real.get("cagr", np.nan), "max_dd": real.get("max_dd", np.nan),
            "rand": mu, "z": z, "pct": pct,
        })
        print(f"  {name:<10} 笔均 {real.get('avg_ret', np.nan):+.4%}  "
              f"外 {m_out.get('avg_ret', np.nan):+.4%}  "
              f"总收益 {real.get('total_ret', np.nan):+.2%}  "
              f"CAGR {real.get('cagr', np.nan):+.2%}  回撤 {real.get('max_dd', np.nan):+.2%}"
              + (f"  | 随机 {mu:+.4%} " + format_z_line(ctrl_mode, z, pct)
                 if a.random_control > 0 else ""))

    if a.random_control > 0:
        print(f"  对照口径：{control_label(ctrl_mode)}（--random-mode {a.random_mode}）")
        print("  " + decision_banner())

    if len(mode_list) > 1:
        df = pd.DataFrame(results_table).sort_values("avg_ret", ascending=False)
        csv = ROOT / "backtest" / "_portfolio_score_cmp.csv"
        df.to_csv(csv, index=False, encoding="utf-8-sig")
        print(f"\n打分对比 → {csv}")

    # 用最后一个 panel 的结果落盘（all 模式下以首个正式打分为准）
    if len(rr["trades"]):
        trades_csv = ROOT / "backtest" / "_portfolio_trades.csv"
        rr["trades"].to_csv(trades_csv, index=False, encoding="utf-8-sig")
        rr["equity"].to_csv(ROOT / "backtest" / "_portfolio_equity.csv",
                            index=False, encoding="utf-8-sig")
        # 同名 .meta.json：让陈旧的 _*.csv 能自证配置口径（top_n/slots/...）。
        write_artifact_meta(trades_csv, rr["trades"], {
            "top_n": a.top_n, "slots": a.slots, "init_cash": a.init_cash,
            "preset": a.preset, "score": a.score, "random_mode": a.random_mode,
        }, n_runs)
        print("交易/净值明细已落盘（含 .meta.json 配置戳）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
