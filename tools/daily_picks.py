"""每日候选清单（P1）。

**信号与打分**与组合回测同源：``load_book → build_panel(PRESETS['allowup'],
SCORERS['composite'])``，取**最新交易日**触发信号的股票，按综合分排序输出。

⚠️ 但**过滤器层不同源**（2026-11-30 复核更正 —— 此前这里写「完全同源」是错的）：
回测 universe 是 ``load_book(min_avg_amount=2e7)``（60 日额≥2,000 万），
本清单在其之上**再叠 1 亿容量门槛**。所以邮件里引用的 ``alpha +0.0665%/笔``
来自 **2e7 universe**，严格说不适用于本清单这个更小的子集 ——
``CANONICAL_ALPHA`` 不能被当成「本清单的 alpha」。

两份产出**不是同一份清单的两种排序**，不要互相当校验：
  * ``python -m tools.daily_picks``      → 少数精选（1 亿 + 量比 + 龙虎榜），可人工下单
  * ``python -m tools.gen_daily_orders`` → 批量建仓池（仅 2,000 万 + 龙虎榜），贴合回测
实测（2026-11-30）：仅信号 80 只 → +1 亿 22 只 → +量比分位 21 只 → +龙虎榜 18 只；
同日 gen_daily_orders 为 73 只。**差距的 96% 就是成交额门槛**（80→22）。

过滤器（可用开关关闭，默认全开）：
  * 名称含 ST / 退                → 剔除（不适合作战标的）
  * 20 日均成交额 < 1 亿           → 剔除（单笔 100~250 万的容量要求；窗口含当日共 21 根）
  * 量比（volume / MA20，不含当日）分位 > 80% → 剔除（6 年 IC -0.033，量比越高越差）
    ⚠️ 与 gen_daily_orders 的 ``vr5_pct``（volume / MA5）**不是同一个量**，同名 ``vr_pct`` 已废弃
  * 近 30 自然日上过龙虎榜         → 剔除（上榜后 5 日超额 -1.37%、20 日 -3.80%）

**可选过滤器（默认关闭，需 ``--mf`` 显式启用）**：
  * 极端主力流入（mf_strength 全市场 ≥90 分位） → 剔除
    依据：2026-11-24 因子研究，倒 U 型，D10 相对中间组 -54 ~ -106 bps（20 日，
    剔涨停/剔大涨大跌/动量分层三层一致）。⚠️ IC 显著性不稳健，故默认关、待 A/B 验收。

用法：
    python -m tools.daily_picks                 # 默认 10 只
    python -m tools.daily_picks --top 20 --no-lhb
    python -m tools.daily_picks --date 2026-10-16 --csv out.csv
    python -m tools.daily_picks --record        # 同时写入 signal_records（source=daily_picks）
    python -m tools.daily_picks --min-picks 0   # 关闭「空仓」判定

候选数下限（``MIN_PICKS``）
--------------------------
候选少于 5 只时不构成一个组合，而是**单票 100%**（2026-10-23 是 0 只、11-02 是 1 只）。
``build_list`` 只负责**判定**并把结果放进 ``df.attrs["empty"]``，不擅自清空清单：
CSV 照常导出、``--record`` 照常落库 —— 度量必须连续，否则次日 review 会回退到更早批次，
反而制造选择性偏差。真正对用户「说不」的是邮件：标题与正文都会标「今日空仓」。

``--record`` 的由来（闭环缺口的补丁）
------------------------------------
在此之前**没有任何代码**把每日候选写进 ``signal_records`` ——
10-19/20/21/22 四批全是历次会话手工补录的。于是「上一批表现」每天都缺数据：
那封 19:00 邮件的 review 区块只能回退到更早的批次，口径越漂越远。
``--record`` 把这步固化进工具本身，让邮件自动化顺手完成落库。
"""
from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta

import numpy as np
import pandas as pd

from backtest.daily_data import load_book, load_names
from data.database import get_connection
from data.signal_tracker import record_signals
from strategies.daily_pullback import PRESETS
from tools.portfolio_backtest import SCORERS, build_panel

MIN_AMOUNT = 1e8        # 20 日均成交额下限（元）
VR_MAX_PCT = 0.80       # 量比分位上限
LHB_DAYS = 30           # 龙虎榜回看窗口（自然日）

# 主力资金强度过滤器（腾讯源 factor_mf_strength）——**默认关闭**，待 A/B 验收后再定。
# 研究结论（2026-11-24，118 个交易日）：因子是**倒 U 型**，中间组最好、两端都差；
# 仅「剔除 D10 极端流入」被三层检验（剔涨停 / 剔大涨大跌 / 动量分层）支持，
# 各层 D10 相对中间组 -54 ~ -106 bps（20 日）。⚠️ IC 统计显著性不稳健
# （NW 修正后 r5 不显著、非重叠取样 n=19 时 t 仅 -1.88），故**不默认启用**。
MF_WINDOW = 5           # 主力资金累计窗口（交易日）
MF_QUANTILE = 0.90      # 极端流入分位（剔除 D10）

# 候选数下限：低于此值判「今日空仓」。
# 理由：等权组合里 1~2 只候选不是「小仓位」，而是**单票 100%**——
# 2026-10-23（0 只）与 11-02（1 只）就是这种情形。实测 10 个交易日里有 4 天 ≤5 只，
# 所以这不是极端个案，而是策略「信号密度随前一日广度摆动」的常态。
# 这个常量是**邮件侧的唯一来源**：tools/daily_picks_mail.py 直接 import 它，
# 不要另写副本（口径类常量重复是本项目反复踩过的坑）。
MIN_PICKS = 5

# 候选清单的列契约。空清单也必须带列名：
#   2026-11-13 空仓日，`--csv` 因提前 return 根本没落盘；即便落了盘，无列名的空文件
#   也会让下游 pd.read_csv 抛 EmptyDataError，邮件链在「空仓」这个非异常分支上整条断掉。
_PICK_COLUMNS = ["code", "name", "industry", "close", "ret20", "dist_ma20",
                 "vr_pct", "vol20", "amt20", "lhb", "score"]


def _empty_picks(signal_date) -> pd.DataFrame:
    """空清单的唯一构造入口 —— **必须**带 ``_PICK_COLUMNS``。

    单独抽成函数是为了让守卫能直接打它：若这里退回 ``pd.DataFrame()``（零列），
    ``to_csv`` 会写出无表头空文件，下游 ``pd.read_csv`` 抛 ``EmptyDataError``，
    空仓日的邮件链就断在这一步（2026-11-13 实测）。
    """
    df = pd.DataFrame(columns=_PICK_COLUMNS)
    df.attrs["signal_date"] = str(signal_date)
    df.attrs["empty"] = True
    return df


def _vr_percentile(panel: dict, day, pool_syms: set | None = None) -> dict:
    """当日量比分位（0~1），volume / 前 20 日均量（不含当日，避免自我稀释）。

    ``pool_syms`` 决定**分母**，这是本函数唯一要紧的参数：

    * ``None``（默认）= **全市场**排名 —— 语义是「这只票今天的量比相对市场有多高」，
      与阈值 0.80 的来源（6 年 IC -0.033，量比在全市场偏高就剔除）一致。
    * 给定集合 = 只在该集合内排名 —— **旧口径（仅当日信号池）**，保留只为做 A/B 对照。
      它会让 ``vr_pct <= 0.80`` 变成「砍掉当日信号里量比最高的 20%」，不管绝对水平，
      实测漏斗常年稳定砍 18~25%（20→15、4→3、182→149）就是这个指纹；
      2026-11-03 实测误杀 31 只（例：原始量比 1.06 被判成 0.85 分位）。

    默认走全市场；旧口径通过 ``vr_scope='pool'`` 显式打开，便于同一天并行对照。
    """
    vals = {}
    for sym, p in panel.items():
        if pool_syms is not None and sym not in pool_syms:
            continue
        j = p["pos"].get(day)
        if j is None or j < 20:
            continue
        v = p["volume"]
        ma = float(np.mean(v[j - 20:j]))
        if ma <= 0:
            continue
        vals[sym] = float(v[j] / ma)
    if not vals:
        return {}
    s = pd.Series(vals)
    return (s.rank(pct=True)).to_dict()


def _lhb_recent(con, day: date, days: int) -> set:
    lo = day - timedelta(days=days)
    rows = con.execute(
        "SELECT DISTINCT symbol FROM lhb_daily WHERE trade_date BETWEEN ? AND ?",
        [lo, day]).fetchall()
    return {r[0] for r in rows}


def _industry_map(con, day: date) -> dict:
    rows = con.execute("""
        WITH lastv AS (
          SELECT symbol, industry_name,
                 ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY start_date DESC) rn
          FROM industry_class_pit WHERE start_date <= CAST(? AS DATE)
        )
        SELECT symbol, industry_name FROM lastv WHERE rn = 1
    """, [day]).fetchall()
    return {r[0]: r[1] for r in rows}


def _mf_extreme_set(con, day: date, quantile: float = MF_QUANTILE) -> tuple[set, str]:
    """当日被判定「极端主力流入」的股票集合（**全市场**分位）。

    返回 ``(集合, 原因)``：原因非空表示**本层被跳过**及为什么，调用方必须打印出来。

    读预计算的 ``mf_strength_daily`` 窄表（118 日 × 5,222 只 ≈ 59 万行），
    **不**现算——现算要对 ``daily_kline``（600 万行）做日期过滤，该条件在旧连接上
    无法跳过行组、会退化成全表扫描（单次数十秒、可致 OOM，2026-11-24 实测）。

    🔴 分母必须是全市场，理由与 ``_vr_percentile`` 的 ``vr_scope`` 完全一致：
    若只在当日信号池（几十只）内排名，``>= 90 分位`` 就退化成「砍掉池内最高的 10%」，
    与因子研究口径（全市场 D10）不符，且小样本下阈值剧烈摆动。

    🔴 **绝不静默使用陈旧数据**（2026-12-12 缺陷 B）：
    旧实现用 ``MAX(trade_date) <= day`` 取「最近可用的一天」，于是当
    ``mf_strength_daily`` 停在 2026-11-20、而信号日是 2026-12-12 时，它会
    **拿 3 周前的全市场分位阈值去过滤今天的候选**——不报错、不跳过、日志上还写着
    「去极端主力流入 N（剔 M）」，看起来完全正常。
    因子分位是**横截面**量，阈值随当日全市场分布漂移，隔 3 周的阈值对今天没有意义。
    现改为：**mf 日期必须等于信号日**，否则跳过并给出原因。

    数据缺失 / 陈旧时返回空集 + 原因，而不是抛异常：宁可少过滤并**明说**，
    也不能让每日清单因为一个可选过滤器而失败。
    """
    try:
        rows = con.execute(
            """SELECT symbol, mf_strength FROM mf_strength_daily
               WHERE trade_date = CAST(? AS DATE) AND mf_strength IS NOT NULL""",
            [day]).fetchall()
    except Exception as exc:  # noqa: BLE001 - 表不存在等：可选过滤器不该拖垮清单
        return set(), f"mf_strength_daily 不可用（{type(exc).__name__}）"

    if not rows:
        # 区分「表里根本没有这一天」与「表空」——两者处置不同，但都跳过。
        try:
            mx = con.execute("SELECT MAX(trade_date) FROM mf_strength_daily").fetchone()[0]
        except Exception:  # noqa: BLE001
            mx = None
        if mx is None:
            return set(), "mf_strength_daily 为空表（本层未生效）"
        return set(), (f"mf_strength_daily 无 {day} 的数据（表内最新 {mx}）；"
                       f"🔴 陈旧数据不得跨日使用，本层跳过")

    vals = {r[0]: r[1] for r in rows}
    if len(vals) < 100:
        return set(), f"mf_strength_daily 当日仅 {len(vals)} 只，不足全市场分位口径（<100），跳过"
    s = pd.Series(vals)
    thr = s.quantile(quantile)
    return set(s[s >= thr].index), ""


def build_list(top: int = 10, use_lhb: bool = True, use_vr: bool = True,
               min_amount: float = MIN_AMOUNT, asof: date | None = None,
               verbose: bool = True, min_picks: int = 0,
               vr_scope: str = "market", use_mf: bool = False,
               ctx: dict | None = None) -> pd.DataFrame:
    """生成当日候选清单。

    :param vr_scope: 量比分位的分母。
        ``'market'``（**生产默认，2026-11-06 起**）＝全市场排名，与阈值 0.80 的研究口径一致；
        ``'pool'`` ＝只在当日信号池内排名（2026-11-03 之前的旧口径，保留供 A/B 对照）。
        🔴 旧口径下 ``vr_pct<=0.80`` 实际是「砍掉当日信号里量比最高的 20%」，恒定砍两成，
        会在缩量日误杀（实测 11-03 误杀 31 只，其中原始量比仅 1.0~1.3）。
    :param use_mf: 是否剔除「极端主力流入」股（``mf_strength`` 全市场 ≥90 分位）。
        **默认 False** —— 因子仍在 A/B 验收期（见 ``MF_QUANTILE`` 处的结论摘要）。
        打开后若 ``fund_flow_daily_tx`` 当日无数据，本层自动跳过（返回空集），
        不会让清单生成失败。
    :param ctx: 复用已加载的 ``{"con", "names", "panel"}``。
        批量对照（同一天要跑两种口径）时，避免反复载入 600 万行；传入时本函数**不关** con。
    """
    if vr_scope not in ("market", "pool"):
        raise ValueError(f"vr_scope 只能是 market / pool，实得 {vr_scope!r}")

    own = ctx is None
    if own:
        con = get_connection()
        names = load_names(con)
        book = load_book(con, min_avg_amount=0, exclude_st=True, names=names, verbose=verbose)
        panel = build_panel(book, PRESETS["allowup"], SCORERS["composite"])
    else:
        con, names, panel = ctx["con"], ctx["names"], ctx["panel"]

    all_dates = sorted({d for p in panel.values() for d in p["dates"]})
    last = np.datetime64(asof) if asof else all_dates[-1]
    last = np.datetime64(last, "ns")
    last_date = pd.Timestamp(last).date()

    # 当日触发信号的股票
    target = {}
    for sym, p in panel.items():
        idx = p["pos"].get(last)
        if idx is None:
            continue
        if not bool(p["sig"][idx]):
            continue
        if not np.isfinite(p["score"][idx]):
            continue
        target[sym] = idx
    if verbose:
        print(f"\n[date] {last_date}  触发信号 {len(target)} 只")
        # 口径必须显式：同一天 gen_daily_orders 会给出数倍于此的「候选」，
        # 两者差异来自成交额门槛（1 亿 对 2,000 万），不是任何一方算错。
        print("[口径] 精选项：回测 universe(2,000万) 之上再叠 1亿容量门槛"
              + (" + 量比分位≤80%" if use_vr else "")
              + (" + 去龙虎榜" if use_lhb else "")
              + " ⇒ 候选数本就远少于批量池")

    vr_pct = {}
    if use_vr:
        pool = set(target) if vr_scope == "pool" else None
        vr_pct = _vr_percentile(panel, last, pool_syms=pool)
    lhb = _lhb_recent(con, last_date, LHB_DAYS) if use_lhb else set()
    ind = _industry_map(con, last_date)
    # 主力资金极端流入集合（全市场分位），必须在 con 关闭前查
    mf_ext, mf_why = _mf_extreme_set(con, last_date) if use_mf else (set(), "")
    if own:
        con.close()

    rows = []
    for sym, j in target.items():
        p = panel[sym]
        c, v = p["close"], p["volume"]
        if j < 21:
            continue
        amt20 = float(np.mean(v[j - 20:j + 1] * c[j - 20:j + 1]))
        ret20 = float(c[j] / c[j - 20] - 1)
        ma20 = float(np.mean(c[j - 20:j + 1]))
        rets = np.diff(c[j - 20:j + 1]) / c[j - 20:j]
        rows.append({
            "code": sym,
            "name": names.get(sym, ""),
            "industry": ind.get(sym, ""),
            "close": float(c[j]),
            "ret20": ret20,
            "dist_ma20": float(c[j] / ma20 - 1) if ma20 else np.nan,
            "vr_pct": vr_pct.get(sym, np.nan),
            "vol20": float(np.std(rets, ddof=1)) if len(rets) > 1 else np.nan,
            "amt20": amt20,
            "lhb": sym in lhb,
            "score": float(p["score"][j]),
        })
    df = pd.DataFrame(rows)
    if df.empty:
        return _empty_picks(last_date)

    # 漏斗（便于看每层剔掉多少）
    n0 = len(df)
    df = df[~df["name"].str.upper().str.contains("ST", na=False)]
    df = df[~df["name"].str.contains("退", na=False)]
    n1 = len(df)
    df = df[df["amt20"] >= min_amount]
    n2 = len(df)
    if use_vr:
        df = df[df["vr_pct"].notna() & (df["vr_pct"] <= VR_MAX_PCT)]
    n3 = len(df)
    if use_lhb:
        df = df[~df["lhb"]]
    n4 = len(df)
    mf_cut = 0
    if use_mf and mf_ext:
        _before = len(df)
        df = df[~df["code"].isin(mf_ext)]
        mf_cut = _before - len(df)
    n5 = len(df)
    if verbose:
        funnel = (f"[funnel] 信号 {n0} → 去ST {n1} → 20日均额≥{min_amount/1e8:.1f}亿 {n2}"
                  f" → 量比分位≤{VR_MAX_PCT:.0%} {n3} → 去龙虎榜 {n4}")
        if use_mf:
            funnel += (f" → 去极端主力流入 {n5}（剔{mf_cut}）"
                       if mf_ext else f" → 去极端主力流入 **跳过**：{mf_why}")
        print(funnel)

    out = df.sort_values("score", ascending=False).head(top).reset_index(drop=True)
    # 把「这份清单对应哪个信号日」带出去：--record 要用它当 signal_date，
    # 免得调用方再猜一次（猜错会把候选记到错误的交易日上）。
    out.attrs["signal_date"] = str(last_date)
    out.attrs["empty"] = bool(min_picks) and len(out) < int(min_picks)
    if out.attrs["empty"] and verbose:
        print(f"[skip] 候选 {len(out)} 只 < 阈值 {int(min_picks)} 只 ⇒ 今日空仓"
              f"（清单仍导出供察看，按约定不开新仓）")
    return out


def _build_record_frame(df: pd.DataFrame, close_map: dict) -> pd.DataFrame:
    """把候选清单转成 signal_records 需要的 [code, name, price, score]。

    price **只取** ``close_map``（= signal_date 当日 ``daily_kline.close``），
    不用 df 自带的 ``close``：前者是落库口径的权威值，后者来自 panel 内存副本，
    两者一旦分叉（如 refresh_qfq 中途改价）会让事后校验的基准价与 K 线不一致。
    当日无收盘价（停牌等）的标的直接丢弃 —— signal_price 不能为空，
    否则前向收益无定义。
    """
    rows = []
    for _, r in df.iterrows():
        code = str(r["code"]).strip().zfill(6)
        price = close_map.get(code)
        if price is None or (isinstance(price, float) and pd.isna(price)):
            continue
        rows.append({
            "code": code,
            "name": str(r["name"]) if pd.notna(r["name"]) else "",
            "price": float(price),
            "score": float(r["score"]) if pd.notna(r["score"]) else None,
        })
    return pd.DataFrame(rows, columns=["code", "name", "price", "score"])


def record_picks(df: pd.DataFrame, signal_date: str,
                 source: str = "daily_picks") -> int:
    """把当日候选写入 ``signal_records``，返回写入行数。

    完整替换语义，但顺序是**先插后删**（不是先删后插）：
      1. 写入/覆盖本次清单；
      2. 再删掉同 ``(signal_date, source)`` 里**不在本次清单中**的残留行。
    这样中间任何一步失败都不会先丢掉当天已有记录（先删后插会有个"空窗"）。
    主键 ``(signal_date, symbol, source)`` + INSERT OR REPLACE 只防「同一条重复」，
    不会删除被挤出清单的旧成员（与 record_daily_signals 同一个教训）。

    只动 ``source='daily_picks'``，不碰 ``factor_top`` / ``factor_bottom``
    或 UI 写入的其它来源。
    """
    if df is None or df.empty:
        print(f"[record] skipped: 0 candidates on {signal_date}")
        return 0

    codes = [str(c).strip().zfill(6) for c in df["code"]]
    ph = ",".join(["?"] * len(codes))
    conn = get_connection()
    try:
        rows = conn.execute(
            f"SELECT symbol, close FROM daily_kline "
            f"WHERE trade_date = CAST(? AS DATE) AND symbol IN ({ph})",
            [str(signal_date), *codes]).fetchall()
    finally:
        conn.close()
    close_map = {str(s).strip(): float(c) for s, c in rows}

    rec = _build_record_frame(df, close_map)
    if rec.empty:
        print(f"[record] skipped: no daily_kline close on {signal_date}")
        return 0

    kept = [str(c) for c in rec["code"]]
    inserted = record_signals(rec, source=source, signal_date=str(signal_date),
                              price_col="price", name_col="name",
                              score_col="score", symbol_col="code")

    ph2 = ",".join(["?"] * len(kept))
    conn = get_connection()
    try:
        evicted = conn.execute(
            f"SELECT COUNT(*) FROM signal_records "
            f"WHERE signal_date = CAST(? AS DATE) AND source = ? "
            f"AND symbol NOT IN ({ph2})",
            [str(signal_date), source, *kept]).fetchone()[0]
        if evicted:
            conn.execute(
                f"DELETE FROM signal_records "
                f"WHERE signal_date = CAST(? AS DATE) AND source = ? "
                f"AND symbol NOT IN ({ph2})",
                [str(signal_date), source, *kept])
        total = conn.execute(
            "SELECT COUNT(*) FROM signal_records "
            "WHERE signal_date = CAST(? AS DATE) AND source = ?",
            [str(signal_date), source]).fetchone()[0]
    finally:
        conn.close()

    print(f"[record] date={signal_date} source={source} candidates={len(df)} "
          f"inserted={inserted} evicted={evicted} total={total}")
    return inserted


def _fmt(df: pd.DataFrame) -> str:
    d = df.copy()
    d["ret20"] = (d["ret20"] * 100).round(1).astype(str) + "%"
    d["dist_ma20"] = (d["dist_ma20"] * 100).round(1).astype(str) + "%"
    d["vr_pct"] = (d["vr_pct"] * 100).round(0).astype("Int64").astype(str) + "%"
    d["vol20"] = (d["vol20"] * 100).round(1).astype(str) + "%"
    d["amt20"] = (d["amt20"] / 1e8).round(2)
    d["lhb"] = np.where(d["lhb"], "是", "")
    d["score"] = d["score"].round(2)
    d["close"] = d["close"].round(2)
    d.columns = ["代码", "名称", "行业", "收盘", "20日涨幅", "距MA20",
                 "量比分位", "20日波动", "日均成交额(亿)", "龙虎榜30日", "综合分"]
    return d.to_string(index=False)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="每日候选清单")
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--no-lhb", action="store_true", help="不剔除龙虎榜股")
    ap.add_argument("--no-vr", action="store_true", help="不剔除高量比")
    ap.add_argument("--min-amount", type=float, default=MIN_AMOUNT)
    ap.add_argument("--date", default="", help="指定日期 YYYY-MM-DD（默认最新）")
    ap.add_argument("--csv", default="", help="导出 CSV 路径")
    ap.add_argument("--record", action="store_true",
                    help="写入 signal_records（source=daily_picks），供事后验证")
    ap.add_argument("--min-picks", type=int, default=MIN_PICKS,
                    help=f"候选数下限，低于此值判「今日空仓」（默认 {MIN_PICKS}，0=不判定）。"
                         "只影响判定与提示，不影响 CSV/落库")
    ap.add_argument("--vr-scope", choices=("market", "pool"), default="market",
                    help="量比分位分母：market=全市场（生产默认，2026-11-06 起）；"
                         "pool=当日信号池内（旧口径，仅对照用）")
    ap.add_argument("--mf", action="store_true",
                    help="启用「极端主力流入」过滤器（剔除 mf_strength 全市场 ≥90 分位，"
                         "默认关；因子仍处 A/B 验收期）")
    a = ap.parse_args(argv)

    asof = date.fromisoformat(a.date) if a.date else None
    df = build_list(top=a.top, use_lhb=not a.no_lhb, use_vr=not a.no_vr,
                    min_amount=a.min_amount, asof=asof, min_picks=a.min_picks,
                    vr_scope=a.vr_scope, use_mf=a.mf)
    # 🔴 CSV 必须在「空清单提前 return」之前写：空仓日下游仍要读它渲染「今日空仓」邮件。
    #    之前放在 return 之后，导致空仓日既不落盘、又打印「清单仍导出供察看」——
    #    一句假承诺（2026-11-13 踩到，邮件链因此断在 daily_picks_mail 的 rc=2）。
    if a.csv:
        df.to_csv(a.csv, index=False, encoding="utf-8-sig")
        print(f"CSV → {a.csv}")
    if df.empty:
        print("当日无符合条件的候选")
        if a.record:
            print(f"[record] skipped: 0 candidates on {df.attrs.get('signal_date')}")
        return 0
    print()
    print(_fmt(df))
    if a.record:
        signal_date = df.attrs.get("signal_date")
        if not signal_date:
            print("[record] ERROR: signal_date missing（build_list 未带回日期）")
            return 2
        # 空仓日照样落库：review 是「信号质量」的度量，不是「实盘盈亏」的账本。
        # 若空仓日不落库，次日邮件会回退到更早的批次，度量出现选择性缺失
        # （只统计真正开仓的日子），那才是更严重的偏差。
        record_picks(df, signal_date)
        if df.attrs.get("empty"):
            print("[record] note: 今日判空仓，仍落库以保持度量连续（source 不变）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
