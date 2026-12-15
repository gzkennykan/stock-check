# -*- coding: utf-8 -*-
"""每日候选邮件正文生成（P3）。

把「邮件长什么样」**固化成代码**，避免自动化每次运行时临时拼 HTML 造成样式漂移。

用法：
    python -m tools.daily_picks_mail --csv data_cache/daily_picks_20261019.csv --top 15
输出：
    data_cache/daily_picks_20261019.html   ← HTML 片段，供 SMTP 发信 / 客户端查看
    并打印 SUBJECT / HTML_PATH / ROWS，供自动化流程直接取用

🔴 读 CSV 必须 ``dtype={"code": str}``：否则 pandas 推断成整数，前导零丢失
   （000923 → 923），清单会误导下单。

🔴 三个口径别搞混（2026-11-02 / 11-20 两次修正）：
   * 「上一批表现」= **次日开盘买入** → 截止日收盘（可成交口径，与回测一致）；
     旧实现用信号日收盘价，比真实可成交结果每天悲观 0.08~0.17pp。
   * 「候选数 < 阈值」= **今日空仓**，正文顶部出横幅、标题也改写，
     避免 1~2 只候选被当成一个「等权组合」（那实际是单票 100%）。
   * 「基准」= **流动性匹配**（信号日 20 日均额 ≥ 1 亿，与候选池同一门槛），
     不是全市场等权。原因：候选池只含流动票，拿它比含微盘的全市场，
     20 日尺度上会系统性偏负 **0.76pp**（2026-11-20 A/B 实测：同一批票
     −0.60% vs +0.16%）。库缺 ``amount`` 时自动退回全市场，且**把口径印在正文里**，
     不许静默换基准。
"""
from __future__ import annotations

import argparse
import datetime as dt
import math
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data_cache"

# 涨=红 / 跌=绿（本项目唯一语义，禁止反向）
UP, DOWN = "#E4393F", "#2E9E44"

# 「上一批表现」里除 T+1 之外还要看的持有期。20 = 策略设计持有期
# （``analysis/significance.py::CANONICAL_ALPHA`` 的 horizon_days），5 = 中途对照。
REVIEW_HORIZONS = (5, 20)

# 「同类股」门槛：与 tools.daily_picks.MIN_AMOUNT 同一数值。这里不 import 它，
# 因为 daily_picks 会拉起 backtest/strategies 一整条重依赖，邮件生成器用不到。
LIQ_MIN_AMOUNT = 1e8
# 同类股样本数下限：低于此值说明库还没回填够，退回全市场口径，
# 免得拿几十只票的均值当基准。测试里 monkeypatch 改小即可，不必造 200 只股票。
LIQ_MIN_NAMES = 200


def _market_avg(con, sig_date, entry_date, exit_date) -> tuple[float, str]:
    """同期「同类股」等权收益，返回 ``(收益, 口径标签)``。

    口径＝**信号日** 20 日均成交额 ≥ ``LIQ_MIN_AMOUNT`` 的全体股票，
    在 ``entry_date`` 开盘 → ``exit_date`` 收盘的等权收益。
    用信号日的流动性而不是买入日：候选池本身就是按信号日 ``amt20`` 筛的，
    且买入日的成交额要等收盘才知道 —— 用它等于给基准开一个前视口子。

    库缺 ``amount`` 列 / 窗口不足 21 根 / 同类股 < ``LIQ_MIN_NAMES`` 只时退回**全市场等权**，
    并把「全市场」写进标签由调用方印出来。🔴 绝不静默换基准：
    两种口径在 20 日尺度上差 0.76pp，读者必须知道自己看的是哪一种。
    """
    lo = sig_date - dt.timedelta(days=60)
    try:
        row = con.execute("""
            WITH w AS (
              SELECT symbol, trade_date, amount,
                     AVG(amount) OVER (PARTITION BY symbol ORDER BY trade_date
                                       ROWS BETWEEN 20 PRECEDING AND CURRENT ROW) AS amt20,
                     COUNT(amount) OVER (PARTITION BY symbol ORDER BY trade_date
                                         ROWS BETWEEN 20 PRECEDING AND CURRENT ROW) AS n
              FROM daily_kline
              WHERE trade_date BETWEEN CAST(? AS DATE) AND CAST(? AS DATE)
            ),
            liq AS (
              SELECT symbol FROM w
              WHERE trade_date = CAST(? AS DATE) AND n >= 21 AND amt20 >= ?
            )
            SELECT AVG(kx.close / ko.open - 1) AS m, COUNT(*) AS k
            FROM daily_kline ko
            JOIN daily_kline kx ON kx.symbol = ko.symbol
                               AND kx.trade_date = CAST(? AS DATE)
            WHERE ko.trade_date = CAST(? AS DATE)
              AND ko.open > 0 AND kx.close > 0
              AND ko.symbol IN (SELECT symbol FROM liq)
        """, [lo, sig_date, sig_date, LIQ_MIN_AMOUNT, exit_date, entry_date]).fetchone()
        if row and row[0] is not None and (row[1] or 0) >= LIQ_MIN_NAMES:
            return float(row[0]), "同类(≥1亿)"
    except Exception as exc:                     # noqa: BLE001 - 缺 amount 是预期降级路径
        print(f"[review] 同类基准不可用（{type(exc).__name__}: {exc}）→ 退回全市场",
              file=sys.stderr)

    row = con.execute("""
        SELECT AVG(kx.close / ko.open - 1), COUNT(*)
        FROM daily_kline ko
        JOIN daily_kline kx ON kx.symbol = ko.symbol
                           AND kx.trade_date = CAST(? AS DATE)
        WHERE ko.trade_date = CAST(? AS DATE)
          AND ko.open > 0 AND kx.close > 0
    """, [exit_date, entry_date]).fetchone()
    return (float(row[0]) if row and row[0] is not None else float("nan")), "全市场"


def _horizon_block(con, cal, cal_pos, latest, asof, h: int, pct) -> str:
    """渲染「持有 h 个交易日」的对照行；找不到已满 h 日的批次则返回空串。

    🔴 不能沿用「上一批」那个批次：最近一批的入场日永远是**今天**，T+5/T+20 永远不到期，
       写死在同一批上就是死代码。这里沿批次倒序找**最近一个已满 h 个交易日**的批次。
    🔴 ``latest`` = 行情截止日，调用方必须传 ``asof``（不是日历末根）：否则历史回放时
       ``t_date`` 可越过 asof 取到尚未发生的收盘价。
    """
    cands = [r[0] for r in con.execute("""
        SELECT DISTINCT signal_date FROM signal_records
        WHERE source = 'daily_picks' AND signal_date < CAST(? AS DATE)
        ORDER BY signal_date DESC LIMIT 60
    """, [asof]).fetchall()]
    if not cands:
        return ""

    for s in cands:
        e = next((d for d in cal if d > s), None)      # 入场日 = 信号日之后第一个交易日
        if e is None:
            continue
        i = cal_pos.get(e)
        if i is None or i + h - 1 >= len(cal):
            continue                                    # 未满 h 个交易日
        t_date = cal[i + h - 1]
        if t_date > latest:
            continue                                    # 日历还没走到那一天
        b = con.execute(f"""
            SELECT AVG(k{h}.close / ko.open - 1)
            FROM signal_records r
            JOIN daily_kline ko ON ko.symbol = r.symbol
                               AND ko.trade_date = CAST(? AS DATE)
            JOIN daily_kline k{h} ON k{h}.symbol = r.symbol
                                 AND k{h}.trade_date = CAST(? AS DATE)
            WHERE r.source = 'daily_picks' AND r.signal_date = CAST(? AS DATE)
              AND ko.open > 0 AND k{h}.close > 0
        """, [e, t_date, s]).fetchone()
        if not (b and b[0] is not None):
            continue
        r_h = float(b[0])
        m_h, basis = _market_avg(con, s, e, t_date)
        if math.isnan(m_h):
            continue
        ex = r_h - m_h
        label = f"持有 {h} 个交易日" + ("（策略设计持有期）" if h == 20 else "")
        return (
            f"<br><b>{label}</b>（{s} 信号 → {e} 开盘 → {t_date} 收盘）："
            f"等权 <b>{pct(r_h)}</b> vs {basis} {pct(m_h)} ⇒ "
            f"超额 <b><font color='{UP if ex >= 0 else DOWN}'>{pct(ex)}</font></b>"
        )
    return ""


def build_review_html(con, asof=None) -> str:
    """渲染「上一批清单表现」区块。

    取 ``signal_records`` 中 ``source='daily_picks'`` 最近一批（signal_date < asof），
    算等权收益，并与**同类股基准**（信号日 20 日均额 ≥ 1 亿的等权；缺 ``amount``
    时退回全市场，口径标签写在正文里）同期收益对比。

    🔴 成交口径 = **信号日之后第一个交易日的开盘价买入**，不是信号日收盘价。
    这是回测的口径（``strategies/daily_pullback.py:33``「d 日收盘产生 → d+1 日开盘成交」，
    ``backtest/daily_engine.py`` 的 ``try_buy(op[i], ...)``），也是**唯一可成交**的口径：
    信号在 d 日收盘后才产生，不可能按 d 日收盘价成交。

    2026-11-02 之前的实现用的是 ``signal_price``（= d 日收盘）→ asof 收盘，
    实测比可成交口径**每天悲观 0.08~0.17pp**（8 个批次累计差 0.6~1.3pp），
    而这个偏差量级是单笔 alpha（+0.0665%）的 5~7 倍 ⇒ 必须按开盘口径算。

    :param con: duckdb 连接（只读即可）
    :param asof: 截止交易日；None 取库内最新交易日
    :return: HTML 片段；无上一批数据时返回空串
    """
    if asof is None:
        row = con.execute("SELECT MAX(trade_date) FROM daily_kline").fetchone()
        if not row or row[0] is None:
            return ""
        asof = row[0]

    prev = con.execute("""
        SELECT MAX(signal_date) FROM signal_records
        WHERE source = 'daily_picks' AND signal_date < CAST(? AS DATE)
    """, [asof]).fetchone()
    if not prev or prev[0] is None:
        return ""
    sig_date = prev[0]

    entry = con.execute("""
        SELECT MIN(trade_date) FROM daily_kline WHERE trade_date > CAST(? AS DATE)
    """, [sig_date]).fetchone()
    if not entry or entry[0] is None:
        return ""
    entry_date = entry[0]

    batch = con.execute("""
        SELECT r.symbol, COALESCE(s.name, '') AS name,
               ko.open AS entry_open, kx.close AS close
        FROM signal_records r
        JOIN daily_kline ko ON ko.symbol = r.symbol AND ko.trade_date = CAST(? AS DATE)
        JOIN daily_kline kx ON kx.symbol = r.symbol AND kx.trade_date = CAST(? AS DATE)
        LEFT JOIN stock_info s ON s.symbol = r.symbol
        WHERE r.source = 'daily_picks' AND r.signal_date = CAST(? AS DATE)
          AND ko.open > 0 AND kx.close > 0
    """, [entry_date, asof, sig_date]).fetchdf()
    if batch.empty:
        return ""

    batch["ret"] = batch["close"] / batch["entry_open"] - 1.0
    mkt_ret, basis = _market_avg(con, sig_date, entry_date, asof)

    avg = float(batch["ret"].mean())
    excess = avg - mkt_ret if mkt_ret == mkt_ret else float("nan")
    wins = int((batch["ret"] > 0).sum())
    n = len(batch)
    best = batch.loc[batch["ret"].idxmax()]
    worst = batch.loc[batch["ret"].idxmin()]

    def pct(v):
        return "-" if v != v else f"{v * 100:+.2f}%"

    # ── 持有 5 / 20 个交易日的对照 ──
    # 为什么要加：实测买入日 T+1 普遍偏弱，而策略设计持有约 20 个交易日
    # （``CANONICAL_ALPHA`` 的 horizon_days）—— 评估窗口和持有窗口必须对齐。
    # 2026-11-20 的 8×scorer A/B 进一步确认：同一批候选的日频超额
    # H1 −0.06% / H5 −0.12% / H20 +0.15%，只看 T+1 就是拿错窗口评价策略。
    t_horizon_html = ""
    try:
        cal = [r[0] for r in con.execute(
            "SELECT DISTINCT trade_date FROM index_daily ORDER BY trade_date").fetchall()]
    except Exception as exc:  # noqa: BLE001 - index_daily 缺失/为空时只是不显示多窗口
        print(f"[review] 多窗口跳过：{type(exc).__name__}: {exc}", file=sys.stderr)
        cal = []

    if cal:
        cal_pos = {d: i for i, d in enumerate(cal)}
        # 🔴 上界必须是 asof 而不是 cal[-1]：index_daily 的末根可能晚于 asof
        #    （历史回放/补渲染时），用 cal[-1] 会让 T+5/T+20 取到 asof 之后的价格＝前视。
        for h in REVIEW_HORIZONS:
            t_horizon_html += _horizon_block(con, cal, cal_pos, asof, asof, h, pct)

    col = UP if excess >= 0 else DOWN
    window = (f"{entry_date} 开盘 → {asof} 收盘" if entry_date != asof
              else f"{asof} 开盘 → 收盘")
    return (
        "<div style='margin:10px 0 16px;padding:10px 12px;background:#f7f8fa;"
        "border-left:3px solid #4a6fa5;font-size:13px;line-height:1.7'>"
        f"<b>上一批表现</b>（{sig_date} 信号 → {window}，{n} 只）<br>"
        f"等权 <b>{pct(avg)}</b> vs {basis} {pct(mkt_ret)} ⇒ "
        f"超额 <b><font color='{col}'>{pct(excess)}</font></b>；"
        f"上涨 {wins}/{n}；"
        f"最好 {best['name']} <font color='{UP}'>{pct(best['ret'])}</font>，"
        f"最差 {worst['name']} <font color='{DOWN}'>{pct(worst['ret'])}</font>"
        f"{t_horizon_html}"
        "<br><span style='color:#999;font-size:12px'>"
        "（次日开盘买入口径，与回测一致。基准＝信号日 20 日均额≥1亿的同类股等权——"
        "候选池只含流动票，比含微盘的全市场会系统性偏负。买入日普遍偏弱、"
        "T+3~T+20 多会收回，单批噪声极大，勿据此判断策略好坏）"
        "</span>"
        "</div>")


#: 🔴 观察期开关（2026-12-12 起）。True ⇒ 邮件顶部强制加「仅观察、勿下单」横幅。
#: 依据：36 个信号日累计 −12.79%，同期市场 +5.60%（差 −18.39pp）；
#:       ≥10 只候选的 21 个批次日内超额 −0.54pp（t=−2.16，显著为负）。
#: 验证通过（样本外为正）后改回 False 即可恢复「可执行」口径。
OBSERVE_MODE = True

_OBSERVE_BANNER = (
    "<div style='margin:10px 0 12px;padding:10px 12px;background:#FDECEC;"
    "border-left:3px solid #C0392B;font-size:13px;line-height:1.7'>"
    "<b>⚠️ 策略处于观察期 —— 请勿据此下单</b><br>"
    "36 个信号日实测：累计 <b>−12.79%</b>，同期市场 <b>+5.60%</b>（差 −18.39pp）；"
    "候选 ≥10 只的日子日内超额 −0.54pp（t=−2.16，显著为负）。<br>"
    "<span style='color:#888'>本邮件仅作记录与观察，不构成买入清单；系统已停止自动生成挂单。</span>"
    "</div>"
)


def build_html(df: pd.DataFrame, top: int = 15, funnel: str = "",
               review_html: str = "", min_picks: int = 0,
               total: int = 0) -> str:
    """把候选表渲染成 HTML 片段。df 需含 code/name/industry/close/ret20/vr_pct/amt20/score。

    :param min_picks: 候选数下限。候选总数 ``< min_picks`` 时在正文顶部加「今日空仓」横幅，
        并让调用方把标题也改成空仓口径。0 = 不判定。
    :param total: 候选总数（漏斗末位，= 通过全部过滤器的候选池）。``0`` = 用 CSV 行数。
        🔴 候选数口径**永远用 total**，不要用 ``len(df)``：CSV 是 ``--top`` 截断后的前 N 只
        （如 top=30 而候选池 59 只），拿行数印「候选 N 只」会与标题/漏斗行互相矛盾。
    """
    n_all = len(df)
    n_total = total if total > 0 else n_all
    head_rows = df.head(top)

    rows = []
    for _, r in head_rows.iterrows():
        ret = float(r["ret20"]) * 100
        color = UP if ret >= 0 else DOWN
        ind = "" if pd.isna(r["industry"]) else str(r["industry"])
        rows.append(
            f"<tr><td>{r['code']}</td><td>{r['name']}</td><td>{ind}</td>"
            f"<td align='right'>{float(r['close']):.2f}</td>"
            f"<td align='right'><font color='{color}'>{ret:+.1f}%</font></td>"
            f"<td align='right'>{float(r['vr_pct']) * 100:.0f}%</td>"
            f"<td align='right'>{float(r['amt20']) / 1e8:.2f}</td>"
            f"<td align='right'>{float(r['score']):.2f}</td></tr>")

    # 空仓横幅：用中性警示色（不是 UP/DOWN）—— 涨红跌绿只表达价格方向，
    # 「今天不交易」是状态，两者混用会让读者误以为组合下跌。
    banner = ""
    if min_picks and n_total < min_picks:
        banner = (
            "<div style='margin:10px 0 12px;padding:10px 12px;background:#FFF8E6;"
            "border-left:3px solid #C8901A;font-size:13px;line-height:1.7'>"
            f"<b>今日空仓</b>：仅 <b>{n_total}</b> 只候选（阈值 {min_picks} 只）⇒ "
            "候选数不足，按约定<b>不开新仓</b>；下表仅供察看，不构成买入清单。"
            "</div>")
    elif min_picks:
        banner = (
            "<div style='margin:10px 0 12px;padding:10px 12px;background:#F3F7F3;"
            "border-left:3px solid #4a6fa5;font-size:13px;line-height:1.7'>"
            f"候选 <b>{n_total}</b> 只，达到开仓下限 {min_picks} 只。"
            "</div>")

    summary = funnel or f"共 {n_total} 只候选（已剔除 ST/退、成交额&lt;1亿、量比最高 20%、近30日龙虎榜）"
    return "\n".join([
        "<div style=\"font-family:Segoe UI,Arial,sans-serif;font-size:14px;color:#222\">"
        "<p><b>每日候选 · __DATE__</b></p>"
        f"<p>{summary}；下表前 {min(top, n_all)} 只。</p>",
        (_OBSERVE_BANNER if OBSERVE_MODE else ""),   # 观察期横幅（置顶，先于一切）
        banner,
        review_html,
        "<table border='1' cellspacing='0' cellpadding='5' "
        "style='border-collapse:collapse;font-size:13px'>"
        "<tr style='background:#f2f3f5'><th>代码</th><th>名称</th><th>行业</th>"
        "<th>收盘</th><th>20日涨幅</th><th>量比分位</th><th>成交额(亿)</th><th>综合分</th></tr>",
        *rows,
        "</table>"
        "<p style='color:#888;font-size:12px;line-height:1.6'>"
        "口径：与组合回测同源（前一日涨≥3% + 当日缩量回踩；排序 = z(前日涨幅) − z(量比)；"
        "信号日收盘产生 → 次日开盘成交）。<br>"
        "已剔除：ST/退、20日均成交额&lt;1亿、量比当日分位&gt;80%、近30日上过龙虎榜。<br>"
        "⚠️ 单笔选股 alpha 仅 +0.0665%/笔，按窗口聚类后不显著；万1 佣金规费 0.072%/来回，约等于 alpha。<br>"
        "⚠️ 仅为候选清单，不含仓位建议，请自行复核后下单。</p>"
        "</div>",
    ])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="生成每日候选邮件 HTML")
    ap.add_argument("--csv", required=True, help="daily_picks 导出的 CSV")
    ap.add_argument("--top", type=int, default=15)
    ap.add_argument("--funnel", default="", help="漏斗文字（可选，如 69→48→40→33）")
    ap.add_argument("--date", default="", help="日期字符串，默认取 CSV 文件名中的 8 位")
    ap.add_argument("--total", type=int, default=0,
                    help="候选总数（漏斗末位；用于邮件标题与正文「候选 N 只」横幅/空仓判定；0=用 CSV 行数）")
    ap.add_argument("--review", action="store_true",
                    help="附带「上一批清单表现」区块（需读库；无上一批时静默跳过）")
    ap.add_argument("--min-picks", type=int, default=None,
                    help="候选数下限；低于此值标题与正文标记「今日空仓」。"
                         "留空=沿用 tools.daily_picks.MIN_PICKS（5），0=不判定")
    a = ap.parse_args(argv)

    csv_path = Path(a.csv)
    if not csv_path.is_absolute():
        csv_path = ROOT / csv_path
    if not csv_path.exists():
        print(f"[error] CSV 不存在: {csv_path}", file=sys.stderr)
        return 2

    # 空仓日**不是异常**：0 候选也要出一封「今日空仓」邮件（build_html 的空仓横幅已支持）。
    # 2026-11-13 之前这里 rc=1 直接退出，导致空仓日整条邮件链断掉 —— 而空仓恰是需要
    # 明确通知的状态（不通知＝用户以为漏发了，或误以为系统挂了）。
    try:
        df = pd.read_csv(csv_path, dtype={"code": str})
    except pd.errors.EmptyDataError:          # 零字节文件（无表头）也不该拦断
        df = pd.DataFrame()
    if df.empty:
        print("[warn] CSV 无候选行 → 按「今日空仓」渲染（不再中止）", file=sys.stderr)

    # 阈值单一来源：优先用 daily_picks 里的常量，避免两个文件各写一份
    # （口径类常量重复是本项目反复踩过的坑）。导入放在这里而不是模块级，
    # 是因为 daily_picks 会拉起 backtest/strategies 一整条重依赖，测试不需要。
    min_picks = a.min_picks
    if min_picks is None:
        try:
            from tools.daily_picks import MIN_PICKS as _MP
            min_picks = int(_MP)
        except ImportError:                     # 依赖缺失时退回内置默认值
            min_picks = 5
    min_picks = max(0, int(min_picks))

    date_str = a.date or (csv_path.stem[-8:] if len(csv_path.stem) >= 8 else "")
    if len(date_str) == 8:
        date_str = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:]}"

    review_html = ""
    if a.review:
        try:
            import duckdb
            con = duckdb.connect(str(DATA / "stock_system.duckdb"), read_only=True)
            review_html = build_review_html(con)
            con.close()
            print(f"REVIEW={'ok' if review_html else 'none'}")
        except Exception as e:                      # 库被占用 / 无上一批 → 不影响主流程
            print(f"REVIEW=skipped ({type(e).__name__}: {e})", file=sys.stderr)

    n_total = a.total or len(df)
    html = build_html(df, top=a.top, funnel=a.funnel, review_html=review_html,
                      min_picks=min_picks, total=n_total).replace("__DATE__", date_str)

    out = DATA / f"daily_picks_{date_str.replace('-', '')}.html"
    out.write_text(html, encoding="utf-8")

    if min_picks and n_total < min_picks:
        print(f"EMPTY=1 候选 {n_total} 只 < 阈值 {min_picks} 只 ⇒ 今日空仓")
        print(f"SUBJECT=【候选】{date_str} 今日空仓（候选仅 {n_total} 只，阈值 {min_picks}）")
    else:
        print(f"SUBJECT=【候选】{date_str} 每日候选 {n_total} 只（前 {min(a.top, len(df))}）")
    print(f"HTML_PATH={out}")
    print(f"ROWS={min(a.top, len(df))}")
    print(f"BYTES={len(html.encode('utf-8'))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
