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

🔴 两个口径别搞混（2026-11-02 修正）：
   * 「上一批表现」= **次日开盘买入** → 截止日收盘（可成交口径，与回测一致）；
     旧实现用信号日收盘价，比真实可成交结果每天悲观 0.08~0.17pp。
   * 「候选数 < 阈值」= **今日空仓**，正文顶部出横幅、标题也改写，
     避免 1~2 只候选被当成一个「等权组合」（那实际是单票 100%）。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data_cache"

# 涨=红 / 跌=绿（本项目唯一语义，禁止反向）
UP, DOWN = "#E4393F", "#2E9E44"


def build_review_html(con, asof=None) -> str:
    """渲染「上一批清单表现」区块。

    取 ``signal_records`` 中 ``source='daily_picks'`` 最近一批（signal_date < asof），
    算等权收益，并与**全市场等权**同期收益对比。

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
          AND ko.open > 0
    """, [entry_date, asof, sig_date]).fetchdf()
    if batch.empty:
        return ""

    batch["ret"] = batch["close"] / batch["entry_open"] - 1.0
    mkt = con.execute("""
        SELECT AVG(kx.close / ko.open - 1) AS mkt
        FROM daily_kline ko
        JOIN daily_kline kx ON kx.symbol = ko.symbol AND kx.trade_date = CAST(? AS DATE)
        WHERE ko.trade_date = CAST(? AS DATE)
          AND ko.open > 0 AND kx.close > 0
    """, [asof, entry_date]).fetchone()
    mkt_ret = float(mkt[0]) if mkt and mkt[0] is not None else float("nan")

    avg = float(batch["ret"].mean())
    excess = avg - mkt_ret if mkt_ret == mkt_ret else float("nan")
    wins = int((batch["ret"] > 0).sum())
    n = len(batch)
    best = batch.loc[batch["ret"].idxmax()]
    worst = batch.loc[batch["ret"].idxmin()]

    def pct(v):
        return "-" if v != v else f"{v * 100:+.2f}%"

    # ── 持有 5 个交易日的对照（T+5）──
    # 为什么要加：实测（2026-11-06，10 批/234 只次）买入日 T+1 超额 -0.71%，
    # 但 T+3 转正 +0.03%、T+5 +0.64%。只看 T+1 会天天得出「策略不行」的结论，
    # 而策略设计本身持有约 20 个交易日 —— 评估窗口和持有窗口必须对齐。
    #
    # 🔴 不能沿用「上一批」那个批次：最近一批的入场日永远是**今天**，T+5 永远不到期，
    #    写死在同一批上就是死代码。这里改为：沿批次倒序找**最近一个已满 5 个交易日**的批次。
    t5_html = ""
    try:
        cal = [r[0] for r in con.execute(
            "SELECT DISTINCT trade_date FROM index_daily ORDER BY trade_date").fetchall()]
    except Exception as exc:  # noqa: BLE001 - index_daily 缺失/为空时只是不显示 T+5
        print(f"[review] T+5 跳过：{type(exc).__name__}: {exc}", file=sys.stderr)
        cal = []

    if cal:
        cal_pos = {d: i for i, d in enumerate(cal)}
        latest = cal[-1]
        cands = [r[0] for r in con.execute("""
            SELECT DISTINCT signal_date FROM signal_records
            WHERE source = 'daily_picks' AND signal_date < CAST(? AS DATE)
            ORDER BY signal_date DESC LIMIT 10
        """, [asof]).fetchall()]
        for s in cands:
            e = next((d for d in cal if d > s), None)      # 入场日 = 信号日之后第一个交易日
            if e is None:
                continue
            i = cal_pos.get(e)
            if i is None or i + 4 >= len(cal):
                continue                                    # 未满 5 个交易日
            t5_date = cal[i + 4]
            if t5_date > latest:
                continue
            b5 = con.execute("""
                SELECT AVG(k5.close / ko.open - 1) AS r
                FROM signal_records r
                JOIN daily_kline ko ON ko.symbol = r.symbol AND ko.trade_date = CAST(? AS DATE)
                JOIN daily_kline k5 ON k5.symbol = r.symbol AND k5.trade_date = CAST(? AS DATE)
                WHERE r.source = 'daily_picks' AND r.signal_date = CAST(? AS DATE)
                  AND ko.open > 0 AND k5.close > 0
            """, [e, t5_date, s]).fetchone()
            m5 = con.execute("""
                SELECT AVG(k5.close / ko.open - 1)
                FROM daily_kline ko
                JOIN daily_kline k5 ON k5.symbol = ko.symbol AND k5.trade_date = CAST(? AS DATE)
                WHERE ko.trade_date = CAST(? AS DATE) AND ko.open > 0 AND k5.close > 0
            """, [t5_date, e]).fetchone()
            if not (b5 and b5[0] is not None and m5 and m5[0] is not None):
                continue
            r5, m5v = float(b5[0]), float(m5[0])
            ex5 = r5 - m5v
            t5_html = (
                f"<br><b>持有 5 个交易日</b>（{s} 信号 → {e} 开盘 → {t5_date} 收盘）："
                f"等权 <b>{pct(r5)}</b> vs 全市场 {pct(m5v)} ⇒ "
                f"超额 <b><font color='{UP if ex5 >= 0 else DOWN}'>{pct(ex5)}</font></b>"
            )
            break

    col = UP if excess >= 0 else DOWN
    window = (f"{entry_date} 开盘 → {asof} 收盘" if entry_date != asof
              else f"{asof} 开盘 → 收盘")
    return (
        "<div style='margin:10px 0 16px;padding:10px 12px;background:#f7f8fa;"
        "border-left:3px solid #4a6fa5;font-size:13px;line-height:1.7'>"
        f"<b>上一批表现</b>（{sig_date} 信号 → {window}，{n} 只）<br>"
        f"等权 <b>{pct(avg)}</b> vs 全市场 {pct(mkt_ret)} ⇒ "
        f"超额 <b><font color='{col}'>{pct(excess)}</font></b>；"
        f"上涨 {wins}/{n}；"
        f"最好 {best['name']} <font color='{UP}'>{pct(best['ret'])}</font>，"
        f"最差 {worst['name']} <font color='{DOWN}'>{pct(worst['ret'])}</font>"
        f"{t5_html}"
        "<br><span style='color:#999;font-size:12px'>"
        "（次日开盘买入口径，与回测一致；买入日普遍偏弱、T+3~T+5 多会收回，"
        "单批噪声极大，勿据此判断策略好坏）"
        "</span>"
        "</div>")


def build_html(df: pd.DataFrame, top: int = 15, funnel: str = "",
               review_html: str = "", min_picks: int = 0) -> str:
    """把候选表渲染成 HTML 片段。df 需含 code/name/industry/close/ret20/vr_pct/amt20/score。

    :param min_picks: 候选数下限。``len(df) < min_picks`` 时在正文顶部加「今日空仓」横幅，
        并让调用方把标题也改成空仓口径。0 = 不判定。
    """
    n_all = len(df)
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
    if min_picks and n_all < min_picks:
        banner = (
            "<div style='margin:10px 0 12px;padding:10px 12px;background:#FFF8E6;"
            "border-left:3px solid #C8901A;font-size:13px;line-height:1.7'>"
            f"<b>今日空仓</b>：仅 <b>{n_all}</b> 只候选（阈值 {min_picks} 只）⇒ "
            "候选数不足，按约定<b>不开新仓</b>；下表仅供察看，不构成买入清单。"
            "</div>")
    elif min_picks:
        banner = (
            "<div style='margin:10px 0 12px;padding:10px 12px;background:#F3F7F3;"
            "border-left:3px solid #4a6fa5;font-size:13px;line-height:1.7'>"
            f"候选 <b>{n_all}</b> 只，达到开仓下限 {min_picks} 只。"
            "</div>")

    summary = funnel or f"共 {n_all} 只候选（已剔除 ST/退、成交额&lt;1亿、量比最高 20%、近30日龙虎榜）"
    return "\n".join([
        "<div style=\"font-family:Segoe UI,Arial,sans-serif;font-size:14px;color:#222\">"
        "<p><b>每日候选 · __DATE__</b></p>"
        f"<p>{summary}；下表前 {min(top, n_all)} 只。</p>",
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
                    help="候选总数（用于邮件标题；0=用 CSV 行数）")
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

    html = build_html(df, top=a.top, funnel=a.funnel, review_html=review_html,
                      min_picks=min_picks).replace("__DATE__", date_str)

    out = DATA / f"daily_picks_{date_str.replace('-', '')}.html"
    out.write_text(html, encoding="utf-8")

    total = a.total or len(df)
    if min_picks and len(df) < min_picks:
        print(f"EMPTY=1 候选 {len(df)} 只 < 阈值 {min_picks} 只 ⇒ 今日空仓")
        print(f"SUBJECT=【候选】{date_str} 今日空仓（候选仅 {len(df)} 只，阈值 {min_picks}）")
    else:
        print(f"SUBJECT=【候选】{date_str} 每日候选 {total} 只（前 {min(a.top, len(df))}）")
    print(f"HTML_PATH={out}")
    print(f"ROWS={min(a.top, len(df))}")
    print(f"BYTES={len(html.encode('utf-8'))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
