"""排序函数 A/B：信号与漏斗固定，只换「同一天里挑谁」，看打分有没有增量。

用法
----
    python -m tools.compare_scorers                      # 全样本，top15，H1/H5/H20
    python -m tools.compare_scorers --top 15 --since 2021-08-02
    python -m tools.compare_scorers --out backtest/_cs.txt

只读：不写库、不碰 signal_records、不改生产默认打分。

设计：只改一个变量
------------------
信号（``PRESETS['allowup']``）、宇宙、漏斗（去 ST/退 → 20 日均额 ≥1 亿 →
量比分位 ≤80% → 30 日无龙虎榜）**全部固定**，唯一变量是最后按什么排 top-N。
漏斗后的候选池与排序无关，所以差异 100% 来自「同一天里挑了哪 N 只」。

两条对照，缺一不可
------------------
* ``pool_mean`` = 池内全部候选等权（= 不做排序、全买）。scorer 打不过它 ⇒ 排序是负贡献。
* ``composite``  = 生产在用的那个。其余 scorer 与它做**同日配对**检验，消掉市场噪声。

🔴 三个会把结论带偏的坑（都踩过，代码已按此实现）
--------------------------------------------------
1. **基准必须流动性匹配**。候选池只含流动票，拿它比「含微盘的全市场等权」，
   20 日尺度上系统性偏负。实测同一批票：vs 全市场 −0.60% / vs 同类 +0.16%，**差 0.76pp**。
   本工具一律用「信号日 20 日均额 ≥1 亿」的同类股做基准。
2. **长持有期必须用非重叠子样本**。H20 的日频序列高度自相关，重叠口径会把 t 吹大甚至翻转符号：
   实测 ``neg_dist_ma20`` 相对生产排序，全样本 +0.129pp/t=+1.36，非重叠 −0.424pp/t=−1.31。
   本工具两套 t 都给，**判据只看非重叠那一列**。
3. **本工具是「全样本一次跑完」，不是 walk-forward**。它只能筛掉明显错的，
   不能用来「挑出最好的那个」——按 ``vsProd`` 排序取第一名就是过拟合。
   要定论得在 walk-forward 上按窗口重跑（``tools/walk_forward_portfolio.py``）。
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import numpy as np
import pandas as pd

from backtest.daily_data import load_book, load_names
from data.database import get_connection
from strategies.daily_pullback import PRESETS, compute_features
from tools.portfolio_backtest import SCORERS, _expand_z, build_panel

# 🔴 ``_expand_z`` 是私有名，但必须复用：z 的口径（expanding + shift(1)）与生产打分
#    是同一条，另抄一份迟早漂移。口径类实现只许有一处。

MIN_AMOUNT = 1e8        # 与 tools.daily_picks.MIN_AMOUNT 同一门槛
VR_MAX = 0.80           # 与 tools.daily_picks.VR_MAX_PCT 同一门槛
LHB_DAYS = 30           # 与 tools.daily_picks.LHB_DAYS 同一窗口
DEFAULT_TOP = 15        # 与邮件展示条数一致
HORIZONS = (1, 5, 20)   # 1=次日开→收；5=第5日收盘；20=第20日开盘（对齐 CANONICAL horizon_days）
NONOVERLAP = 20         # 非重叠抽样步长（= 最长持有期）
MIN_LIQ_NAMES = 100     # 基准截面有效样本下限


def pct_rank(col: np.ndarray) -> np.ndarray:
    """当日截面百分位（0~1），NaN 保持 NaN。等价 ``pandas.Series.rank(pct=True)``。

    不用 pandas 是为了能在逐日循环里对 5000 长的列反复调用而不建 Series 开销。
    """
    col = np.asarray(col, dtype=float)
    out = np.full(len(col), np.nan)
    ok = np.isfinite(col)
    m = int(ok.sum())
    if m < 2:
        return out
    order = np.argsort(col[ok], kind="stable")
    r = np.empty(m)
    r[order] = np.arange(1, m + 1, dtype=float)
    out[ok] = r / m
    return out


def daily_top(df: pd.DataFrame, value_col: str, score_col: str, top: int) -> pd.Series:
    """逐日按 ``score_col`` 降序取前 ``top`` 只，返回每日等权 ``value_col`` 的 Series。"""
    out = {}
    for d, g in df.dropna(subset=[value_col]).groupby("d"):
        s = g[score_col].to_numpy(dtype=float)
        ok = np.isfinite(s)
        if not ok.any():
            continue
        idx = np.argsort(-s[ok])[:top]
        out[d] = float(g[value_col].to_numpy(dtype=float)[ok][idx].mean())
    return pd.Series(out).sort_index()


def nonoverlap_t(s: pd.Series, every: int = NONOVERLAP) -> tuple[float, float, int]:
    """每隔 ``every`` 个取一个样本后再算 t —— 长持有期的重叠窗口必须这样去自相关。"""
    v = np.asarray(s, dtype=float)[::every]
    v = v[np.isfinite(v)]
    if len(v) < 5:
        return float("nan"), float("nan"), len(v)
    m = float(v.mean())
    sd = float(v.std(ddof=1))
    return m, (m / (sd / np.sqrt(len(v))) if sd > 0 else float("nan")), len(v)


def _expanding_z(x) -> np.ndarray:
    """``_expand_z`` 的 NaN 安全包装：不可计算处（-inf）改 NaN。

    🔴 直接对 -inf 取负会得到 +inf 并抢到榜首 —— 这是「翻转打分」类实验最容易出的假信号。
    """
    v = np.asarray(_expand_z(x), dtype=float).copy()
    v[~np.isfinite(v)] = np.nan
    return v


def _mean1(col: np.ndarray, minn: int = MIN_LIQ_NAMES) -> float:
    k = int(np.isfinite(col).sum())
    return float(np.nanmean(col)) if k >= minn else float("nan")


def build_frames(con, since: str):
    """载入 + 建矩阵 + 跑漏斗。返回 (df, panel, syms, all_dates, mkt, meta)。

    ``df`` 每行 = 一个「信号日 × 标的」，已过漏斗，带各 scorer 的分数与 H1/H5/H20 超额。
    """
    names = load_names(con)
    book = load_book(con, min_avg_amount=0, exclude_st=True, names=names, verbose=False)
    book = {k: v.sort_values("trade_date").reset_index(drop=True) for k, v in book.items()}
    params = dict(PRESETS["allowup"])

    panel = build_panel(book, params, SCORERS["composite"])
    all_dates = np.array(sorted({d for p in panel.values() for d in p["dates"]}),
                         dtype="datetime64[ns]")
    syms = list(panel)
    n_s, n_d = len(syms), len(all_dates)

    feats, close_m, open_m, vr_m, amt_m = {}, np.full((n_s, n_d), np.nan), \
        np.full((n_s, n_d), np.nan), np.full((n_s, n_d), np.nan, dtype=np.float32), \
        np.full((n_s, n_d), np.nan, dtype=np.float32)
    for si, sym in enumerate(syms):
        f = compute_features(book[sym], params)
        c = f["close"].to_numpy(float)
        n = len(c)
        r20 = np.full(n, np.nan)
        dist = np.full(n, np.nan)
        if n > 20:
            r20[20:] = c[20:] / c[:-20] - 1.0
            ma20 = pd.Series(c).rolling(20, min_periods=20).mean().to_numpy(float)
            with np.errstate(invalid="ignore", divide="ignore"):
                dist = c / ma20 - 1.0
        feats[sym] = {"prev_gain": f["prev_gain"].to_numpy(float),
                      "vol_ratio": f["vol_ratio"].to_numpy(float),
                      "ret20": r20, "dist_ma20": dist}

        p = panel[sym]
        idx = np.searchsorted(all_dates, p["dates"])
        close_m[si, idx], open_m[si, idx] = p["close"], p["open"]
        v = p["volume"]
        if len(v) > 20:
            ma = pd.Series(v).rolling(20, min_periods=20).mean().shift(1).to_numpy(float)
            with np.errstate(invalid="ignore", divide="ignore"):
                vr = v / ma
            vr[~np.isfinite(vr)] = np.nan
            vr_m[si, idx] = vr
            amt_m[si, idx] = pd.Series(v * p["close"]).rolling(
                21, min_periods=21).mean().to_numpy(float)

    liq = np.isfinite(amt_m) & (amt_m >= MIN_AMOUNT)
    with np.errstate(invalid="ignore", divide="ignore"):
        d1 = close_m / open_m - 1.0
    # 基准：信号日流动性匹配（见模块 docstring 坑 1）
    mkt = {}
    for h in HORIZONS:
        mkt[h] = np.full(n_d, np.nan)
    for di in range(n_d):
        mkt[1][di] = _mean1(np.where(liq[:, di], d1[:, di], np.nan))
        if di + 4 < n_d:
            with np.errstate(invalid="ignore", divide="ignore"):
                r = close_m[:, di + 4] / open_m[:, di] - 1.0
            mkt[5][di] = _mean1(np.where(liq[:, di], r, np.nan))
        if di + 20 < n_d:
            with np.errstate(invalid="ignore", divide="ignore"):
                r = open_m[:, di + 20] / open_m[:, di] - 1.0
            r = np.where(np.isfinite(open_m[:, di]) & (open_m[:, di] > 0), r, np.nan)
            mkt[20][di] = _mean1(np.where(liq[:, di], r, np.nan))

    lhb = con.execute("SELECT DISTINCT symbol, trade_date FROM lhb_daily").fetchdf()
    lhb_ev = {s: np.sort(g["trade_date"].to_numpy()).astype("datetime64[D]")
              for s, g in lhb.groupby("symbol")}

    lo = np.datetime64(since)
    rows = []
    for si, sym in enumerate(syms):
        p, f = panel[sym], feats[sym]
        c, v = p["close"], p["volume"]
        for j in np.flatnonzero(p["sig"]):
            if j < 21 or p["dates"][j] < lo or j + 1 >= len(p["dates"]):
                continue
            if not (np.isfinite(f["prev_gain"][j]) and np.isfinite(f["vol_ratio"][j])):
                continue
            rows.append((si, j, p["dates"][j],
                         float(np.mean(v[j - 20:j + 1] * c[j - 20:j + 1])),
                         f["ret20"][j], f["dist_ma20"][j], p["score"][j]))
    df = pd.DataFrame(rows, columns=["si", "j", "d", "amt20", "ret20", "dist_ma20", "s_comp"])
    n0 = len(df)
    df["di"] = np.searchsorted(all_dates, df["d"].to_numpy())

    nm = df["si"].map(lambda x: names.get(syms[x], ""))
    df = df[~(nm.str.upper().str.contains("ST", na=False).to_numpy()
              | nm.str.contains("退", na=False).to_numpy())]
    n1 = len(df)
    df = df[df["amt20"] >= MIN_AMOUNT]
    n2 = len(df)
    pct = {}
    for di, gidx in df.groupby("di").groups.items():
        col = pct_rank(vr_m[:, di])
        for r in gidx:
            pct[r] = col[df.at[r, "si"]]
    df = df.assign(vr_pct=pd.Series(pct))
    df = df[df["vr_pct"].notna() & (df["vr_pct"] <= VR_MAX)]
    n3 = len(df)
    keep = []
    for r in df.itertuples():
        e = lhb_ev.get(syms[r.si])
        if e is None:
            keep.append(True)
            continue
        dd = np.datetime64(r.d, "D")
        k = np.searchsorted(e, dd, side="right") - 1
        keep.append(not (k >= 0 and (dd - e[k]) <= np.timedelta64(LHB_DAYS, "D")))
    df = df[np.array(keep, bool)]
    n4 = len(df)

    z_prev = {s: _expanding_z(feats[s]["prev_gain"]) for s in syms}
    z_vr = {s: _expanding_z(feats[s]["vol_ratio"]) for s in syms}
    z_ret = {s: _expanding_z(feats[s]["ret20"]) for s in syms}
    cand = {
        "composite(prod)": lambda s, j: panel[s]["score"][j],
        "composite_flip": lambda s, j: -z_prev[s][j] - z_vr[s][j],
        "vol_asc_raw": lambda s, j: -feats[s]["vol_ratio"][j],
        "neg_ret20": lambda s, j: -feats[s]["ret20"][j],
        "neg_dist_ma20": lambda s, j: -feats[s]["dist_ma20"][j],
        "combo_vr_ret20": lambda s, j: -z_vr[s][j] - z_ret[s][j],
    }
    for name, fn in cand.items():
        df[name] = [fn(syms[r.si], r.j) for r in df.itertuples()]

    for h in HORIZONS:
        vals, mk = [], []
        for r in df.itertuples():
            si, di = r.si, r.di
            if di + 1 >= n_d:
                vals.append(np.nan)
                mk.append(np.nan)
                continue
            o = open_m[si, di + 1]
            if h == 1:
                out = close_m[si, di + 1]
            elif h == 5:
                out = close_m[si, di + 5] if di + 5 < n_d else np.nan
            else:
                out = open_m[si, di + 20] if di + 20 < n_d else np.nan
            ok = np.isfinite(o) and o > 0 and np.isfinite(out)
            vals.append(out / o - 1.0 if ok else np.nan)
            mk.append(mkt[h][di + 1])
        df[f"r{h}"] = vals
        # 🔴 必须用 ndarray 相减：df 过滤后索引不连续（非 0..n-1），
        #    用 pd.Series(vals) - pd.Series(mk) 会按标签对齐成 NaN。
        df[f"ex{h}"] = np.asarray(vals, dtype=float) - np.asarray(mk, dtype=float)

    meta = {"n_sym": n_s, "n_day": n_d, "funnel": (n0, n1, n2, n3, n4),
            "span": (str(all_dates[0])[:10], str(all_dates[-1])[:10]),
            "scores": list(cand)}
    return df, panel, syms, meta, names


def reconcile(con, df, panel, syms, names, w) -> None:
    """自证：本工具漏斗 top30 必须复现生产 ``signal_records`` 的 daily_picks。

    🔴 没有这一步，后面的所有对比都只是「另一套实现」的意见。
    """
    rec = con.execute(
        "SELECT signal_date, symbol FROM signal_records "
        "WHERE source='daily_picks' AND signal_date >= DATE '2026-11-06'").fetchdf()
    if rec.empty:
        w("[校验] 无 production 记录可对账，跳过")
        return
    rec["signal_date"] = pd.to_datetime(rec["signal_date"]).astype("datetime64[ns]")
    w("=" * 100)
    w("[校验] 本工具漏斗 top30(composite) vs 生产 signal_records 实际记录")
    w("=" * 100)
    w(f"{'日期':<13}{'生产':>6}{'本工具':>8}{'交集':>6}{'仅生产':>7}{'仅本':>6}")
    tp = tm = ti = 0
    for d, g in df.dropna(subset=["ex1"]).groupby("d"):
        if d < np.datetime64("2026-11-06"):
            continue
        s = g["composite(prod)"].to_numpy(float)
        ok = np.isfinite(s)
        mine = {syms[x] for x in g["si"].to_numpy()[ok][np.argsort(-s[ok])[:30]]}
        prod = set(rec[rec["signal_date"] == d]["symbol"])
        if not prod:
            continue
        inter = mine & prod
        tp, tm, ti = tp + len(prod), tm + len(mine), ti + len(inter)
        w(f"{str(d)[:10]:<13}{len(prod):>6}{len(mine):>8}{len(inter):>6}"
          f"{len(prod - mine):>7}{len(mine - prod):>6}")
    if tp:
        w(f"{'合计':<13}{tp:>6}{tm:>8}{ti:>6}  覆盖率 {ti / tp * 100:.1f}%")
        if ti / tp < 0.95:
            w("🔴 覆盖率 <95% —— 漏斗与生产不一致，下面的对比不可信，先修这里。")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="排序函数 A/B（只读）")
    ap.add_argument("--top", type=int, default=DEFAULT_TOP)
    ap.add_argument("--since", default="2021-08-02")
    ap.add_argument("--out", default=str(ROOT / "backtest" / "_compare_scorers.txt"),
                    help="报告落盘路径（默认 backtest/_compare_scorers.txt，已 gitignore）")
    a = ap.parse_args(argv)

    lines: list[str] = []

    def w(s: str = "") -> None:
        lines.append(str(s))
        print(s)

    t0 = time.time()
    con = get_connection()
    try:
        df, panel, syms, meta, names = build_frames(con, a.since)
        w(f"[1] 宇宙 {meta['n_sym']} 只 / 交易日 {meta['n_day']} 天"
          f"（{meta['span'][0]} ~ {meta['span'][1]}）  载入 {time.time() - t0:.0f}s")
        n0, n1, n2, n3, n4 = meta["funnel"]
        w(f"[2] 漏斗 信号 {n0:,} → 去ST {n1:,} → 均额≥1亿 {n2:,}"
          f" → 分位≤80% {n3:,} → 去龙虎榜 {n4:,}")
        reconcile(con, df, panel, syms, names, w)
    finally:
        con.close()

    w()
    w("=" * 100)
    w(f"A/B 结果（每日按各 scorer 排序取前 {a.top} 只；超额＝候选等权 − 同类股等权，%）")
    w("H1=次日开→当日收  H5=→第5日收  H20=→第20日开盘（对齐 CANONICAL_ALPHA horizon_days=20）")
    w("=" * 100)
    w(f"{'scorer':<18}{'笔数':>7}{'H1':>8}{'H5':>8}{'H20':>8}"
      f"{'vs池均':>9}{'vsProd':>9}{'t全样本':>9}{'t非重叠':>9}")
    w("-" * 100)

    pool = {h: df.dropna(subset=[f"ex{h}"]).groupby("d")[f"ex{h}"].mean() for h in HORIZONS}
    scores = meta["scores"]             # 保持定义顺序，别用列名交集（顺序不保证）
    daily = {}
    for name in scores:
        series = {h: daily_top(df, f"ex{h}", name, a.top) for h in HORIZONS}
        daily[name] = series
        base = daily["composite(prod)"][20].reindex(series[20].index).dropna()
        pair = (series[20].reindex(base.index) - base).dropna()
        t_all = (pair.mean() / (pair.std(ddof=1) / np.sqrt(len(pair)))
                 if len(pair) > 2 and pair.std(ddof=1) > 0 else float("nan"))
        _, t_no, _ = nonoverlap_t(pair)
        vs_pool = (series[20] - pool[20].reindex(series[20].index)).dropna()
        n_legs = int(np.isfinite(df[name].to_numpy(float)).sum())
        w(f"{name:<18}{n_legs:>7}"
          f"{series[1].mean() * 100:>+8.2f}{series[5].mean() * 100:>+8.2f}"
          f"{series[20].mean() * 100:>+8.2f}"
          f"{vs_pool.mean() * 100:>+9.2f}{pair.mean() * 100:>+9.2f}"
          f"{t_all:>+9.2f}{t_no:>+9.2f}")
    w("-" * 100)
    w(f"{'pool_mean(全买)':<18}{len(df):>7}"
      f"{pool[1].mean() * 100:>+8.2f}{pool[5].mean() * 100:>+8.2f}"
      f"{pool[20].mean() * 100:>+8.2f}{'':>9}{'':>9}{'':>9}{'':>9}")
    w()
    w("判据（按优先级）：")
    w("  ① 打不过 pool_mean ⇒ 这个排序是负贡献，直接淘汰；")
    w("  ② vsProd 的 **t非重叠** 不显著（|t|≤2）⇒ 换了也白换，别改生产；")
    w("  ③ 只有 ① 为正 且 ② 显著 且 分年方向一致，才值得进 walk-forward 复核。")
    w("  ⚠️ 本工具不是 walk-forward：按 vsProd 排序取第一名就是过拟合。")
    w()
    w("=" * 100)
    w("分年稳定性（H20 日频超额，%）")
    w("=" * 100)
    yrs = sorted({pd.Timestamp(d).year for d in daily["composite(prod)"][20].index})
    w(f"{'scorer':<18}" + "".join(f"{y:>10}" for y in yrs))
    for name in scores:
        s = daily[name][20]
        w(f"{name:<18}" + "".join(
            f"{s[[pd.Timestamp(d).year == y for d in s.index]].mean() * 100:>+10.2f}"
            if any(pd.Timestamp(d).year == y for d in s.index) else f"{'-':>10}"
            for y in yrs))
    w(f"{'pool_mean':<18}" + "".join(
        f"{pool[20][[pd.Timestamp(d).year == y for d in pool[20].index]].mean() * 100:>+10.2f}"
        if any(pd.Timestamp(d).year == y for d in pool[20].index) else f"{'-':>10}"
        for y in yrs))

    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines), encoding="utf-8")
    print(f"[out] {out}  ({time.time() - t0:.0f}s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
