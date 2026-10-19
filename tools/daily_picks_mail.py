# -*- coding: utf-8 -*-
"""每日候选邮件正文生成（P3）。

把「邮件长什么样」**固化成代码**，避免自动化每次运行时临时拼 HTML 造成样式漂移。

用法：
    python -m tools.daily_picks_mail --csv data_cache/daily_picks_20261019.csv --top 15
输出：
    data_cache/daily_picks_20261019.html   ← HTML 片段，供 qq-mail SendMessage 用
    并打印 SUBJECT / HTML_PATH / ROWS，供自动化流程直接取用

🔴 读 CSV 必须 ``dtype={"code": str}``：否则 pandas 推断成整数，前导零丢失
   （000923 → 923），清单会误导下单。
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


def build_html(df: pd.DataFrame, top: int = 15, funnel: str = "") -> str:
    """把候选表渲染成 HTML 片段。df 需含 code/name/industry/close/ret20/vr_pct/amt20/score。"""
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

    summary = funnel or f"共 {n_all} 只候选（已剔除 ST/退、成交额&lt;1亿、量比最高 20%、近30日龙虎榜）"
    return "\n".join([
        "<div style=\"font-family:Segoe UI,Arial,sans-serif;font-size:14px;color:#222\">"
        "<p><b>每日候选 · __DATE__</b></p>"
        f"<p>{summary}；下表前 {min(top, n_all)} 只。</p>"
        "<table border='1' cellspacing='0' cellpadding='5' "
        "style='border-collapse:collapse;font-size:13px'>"
        "<tr style='background:#f2f3f5'><th>代码</th><th>名称</th><th>行业</th>"
        "<th>收盘</th><th>20日涨幅</th><th>量比分位</th><th>成交额(亿)</th><th>综合分</th></tr>",
        *rows,
        "</table>"
        "<p style='color:#888;font-size:12px;line-height:1.6'>"
        "口径：与组合回测同源（前一日涨≥3% + 当日缩量回踩；排序 = z(前日涨幅) − z(量比)）。<br>"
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
    a = ap.parse_args(argv)

    csv_path = Path(a.csv)
    if not csv_path.is_absolute():
        csv_path = ROOT / csv_path
    if not csv_path.exists():
        print(f"[error] CSV 不存在: {csv_path}", file=sys.stderr)
        return 2

    df = pd.read_csv(csv_path, dtype={"code": str})
    if df.empty:
        print("[warn] CSV 为空，不生成 HTML", file=sys.stderr)
        return 1

    date_str = a.date or (csv_path.stem[-8:] if len(csv_path.stem) >= 8 else "")
    if len(date_str) == 8:
        date_str = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:]}"
    html = build_html(df, top=a.top, funnel=a.funnel).replace("__DATE__", date_str)

    out = DATA / f"daily_picks_{date_str.replace('-', '')}.html"
    out.write_text(html, encoding="utf-8")

    print(f"SUBJECT=【候选】{date_str} 每日候选 {len(df)} 只（前 {min(a.top, len(df))}）")
    print(f"HTML_PATH={out}")
    print(f"ROWS={min(a.top, len(df))}")
    print(f"BYTES={len(html.encode('utf-8'))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
