# -*- coding: utf-8 -*-
"""P3 守卫：邮件 HTML 生成器（含「上一批表现」区块）。

🔴 证伪力
* 去掉 ``dtype={"code": str}`` → 用例 1 红（前导零丢失）。
* 涨跌颜色反了 → 用例 2 红（A 股语义：涨=红、跌=绿）。
* top 截断失效 → 用例 3 红。
* 「上一批表现」算错（拿本批当上一批、或基准算错）→ 用例 4 红。
"""
from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

import duckdb
import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tools.daily_picks_mail import (  # noqa: E402
    DOWN, UP, build_html, build_review_html,
)


def _df():
    return pd.DataFrame([
        {"code": "000923", "name": "河钢资源", "industry": "钢铁", "close": 15.13,
         "ret20": -0.110, "vr_pct": 0.39, "amt20": 2.18e8, "score": 3.02},
        {"code": "600048", "name": "保利发展", "industry": "房地产", "close": 5.48,
         "ret20": 0.083, "vr_pct": 0.22, "amt20": 1.23e9, "score": 2.77},
    ])


def _mem_con():
    """内存库：一批信号 + 两日行情，用于验证「上一批表现」的计算。

    🔴 必须带 ``open``：review 的成交口径是「信号日之后第一个交易日**开盘**买入」，
    不是信号日收盘价。旧库结构没有 ``open`` 列时这个用例会直接 BinderException ——
    这正是我们希望的：口径被改回收盘价时，测试必须红。
    """
    con = duckdb.connect(":memory:")
    con.execute("""CREATE TABLE signal_records(
        signal_date DATE, symbol VARCHAR, name VARCHAR, source VARCHAR,
        signal_price DOUBLE, score DOUBLE, created_at TIMESTAMP)""")
    con.execute("CREATE TABLE daily_kline("
                "symbol VARCHAR, trade_date DATE, open DOUBLE, close DOUBLE)")
    con.execute("CREATE TABLE stock_info(symbol VARCHAR, name VARCHAR)")

    d1, d2 = dt.date(2026, 10, 19), dt.date(2026, 10, 20)
    con.executemany("INSERT INTO signal_records VALUES (?,?,?,?,?,?,?)", [
        (d1, "000001", "甲", "daily_picks", 10.0, 1.0, None),
        (d1, "000002", "乙", "daily_picks", 20.0, 2.0, None),
    ])
    con.executemany("INSERT INTO stock_info VALUES (?,?)",
                    [("000001", "甲"), ("000002", "乙"), ("600000", "丙")])
    # d2 开盘刻意与 d1 收盘不同，才能把「开盘买」和「前收买」区分开
    con.executemany("INSERT INTO daily_kline VALUES (?,?,?,?)", [
        ("000001", d1, 9.9, 10.0), ("000002", d1, 20.1, 20.0), ("600000", d1, 9.95, 10.0),
        ("000001", d2, 10.2, 11.0), ("000002", d2, 19.0, 18.0), ("600000", d2, 10.1, 10.5),
    ])
    return con


def test_code_leading_zeros_preserved():
    """代码必须是 6 位带前导零（000923 不能变 923）。"""
    html = build_html(_df())
    assert "000923" in html
    assert ">923<" not in html


def test_up_red_down_green():
    """A 股语义：涨用红 #E4393F，跌用绿 #2E9E44，不能反。"""
    html = build_html(_df())
    up_line = [ln for ln in html.splitlines() if "保利发展" in ln][0]
    down_line = [ln for ln in html.splitlines() if "河钢资源" in ln][0]
    assert UP in up_line and DOWN not in up_line, f"涨的颜色错了: {up_line}"
    assert DOWN in down_line and UP not in down_line, f"跌的颜色错了: {down_line}"


def test_top_truncates_rows():
    """top=1 只渲染 1 行数据。"""
    html = build_html(_df(), top=1)
    assert html.count("<tr><td>") == 1


def test_review_computes_excess_and_counts():
    """按**次日开盘**买入计算：甲 11.0/10.2 = +7.84%、乙 18.0/19.0 = -5.26%。

    市场 600000：10.5/10.1 = +3.96% ⇒ 等权 +1.29% - 3.96% = 超额 -2.67%；上涨 1/2。
    """
    html = build_review_html(_mem_con(), asof=dt.date(2026, 10, 20))
    assert "上一批表现" in html
    assert "上涨 1/2" in html
    assert "+7.84%" in html and "-5.26%" in html
    assert "超额" in html
    excess_line = [ln for ln in html.splitlines() if "超额" in ln][0]
    assert DOWN in excess_line, f"负超额应用跌色: {excess_line}"


def test_review_uses_open_not_signal_close():
    """🔴 口径守卫：成交价必须是**信号日之后第一个交易日的开盘价**。

    若被改回收盘价 / ``signal_price``，收益会变成 +10.00% / -10.00%（d1 收盘→d2 收盘），
    这里断言那两个旧的数字**不得出现**，并断言文案写明「开盘」。
    """
    html = build_review_html(_mem_con(), asof=dt.date(2026, 10, 20))
    assert "+10.00%" not in html and "-10.00%" not in html, \
        "review 又按信号日收盘价算了（应改为次日开盘买入）"
    assert "开盘" in html, "review 文案未标明开盘买入口径"


def test_review_empty_when_no_prev_batch():
    """没有更早的信号批次时返回空串（首次运行不能报错）。"""
    assert build_review_html(_mem_con(), asof=dt.date(2026, 10, 19)) == ""


def test_review_skips_symbols_without_open():
    """次日停牌（无开盘价）的标的不计入批次，避免把 NaN 当 0 收益。"""
    con = _mem_con()
    con.execute("UPDATE daily_kline SET open = NULL "
                "WHERE symbol = '000002' AND trade_date = DATE '2026-10-20'")
    html = build_review_html(con, asof=dt.date(2026, 10, 20))
    assert "上涨 1/1" in html, html


def test_empty_banner_when_below_min_picks():
    """候选数低于下限 ⇒ 正文出「今日空仓」横幅；达标则不出。"""
    df = _df()                                    # 2 只
    html = build_html(df, min_picks=5)
    assert "今日空仓" in html
    assert "不开新仓" in html
    assert "今日空仓" not in build_html(df, min_picks=2)
    assert "今日空仓" not in build_html(df, min_picks=0)


def test_review_block_must_be_before_table():
    """review 区块必须在 <table> 之前 —— 插进表内会产生非法 HTML（2026-10-20 实测过）。"""
    html = build_html(_df(), review_html="<div id='rev'>R</div>")
    assert html.index("<div id='rev'>") < html.index("<table"), "review 区块被插进了表格内部"


def test_total_used_for_banner_and_empty_gate():
    """🔴 候选数横幅/空仓判定必须用 ``total``（漏斗末位），不能用 CSV 行数。

    证伪力（2026-12-15 实测）：CSV 是 ``--top 30`` 截断后的 30 行，候选池 59 只；
    旧实现用 ``len(df)`` ⇒ 横幅印「候选 30 只」而标题/漏斗行印 59，同一封信两个数。
    把横幅/空仓判定改回 ``len(df)`` → 下面断言直接红。
    """
    df = _df()                                     # CSV 2 行
    html = build_html(df, min_picks=1, total=59)
    assert "候选 <b>59</b> 只" in html, html
    assert "候选 <b>2</b> 只" not in html
    # 空仓判定同样按 total：池子 59 只 >= 阈值 5，不得误判空仓
    html_ok = build_html(df, min_picks=5, total=59)
    assert "今日空仓" not in html_ok
    # 池子确实不足阈值时才出空仓横幅
    html_empty = build_html(df, min_picks=5, total=3)
    assert "今日空仓" in html_empty and "仅 <b>3</b> 只候选" in html_empty


def _mem_con_with_index_daily():
    """带 index_daily + 5 个交易日的库：用于验证 T+5 分支能算出来。

    与 ``_mem_con`` 分开，是为了不打乱已有用例对 T+1 精确数字的断言。
    """
    con = duckdb.connect(":memory:")
    con.execute("""CREATE TABLE signal_records(
        signal_date DATE, symbol VARCHAR, name VARCHAR, source VARCHAR,
        signal_price DOUBLE, score DOUBLE, created_at TIMESTAMP)""")
    con.execute("CREATE TABLE daily_kline("
                "symbol VARCHAR, trade_date DATE, open DOUBLE, close DOUBLE)")
    con.execute("CREATE TABLE stock_info(symbol VARCHAR, name VARCHAR)")
    con.execute("CREATE TABLE index_daily(trade_date DATE, symbol VARCHAR)")

    d1 = dt.date(2026, 10, 19)      # 信号日
    d2 = dt.date(2026, 10, 20)      # 买入日（开盘）
    d5 = dt.date(2026, 10, 24)      # 买入日后第 5 个交易日
    con.executemany("INSERT INTO signal_records VALUES (?,?,?,?,?,?,?)", [
        (d1, "000001", "甲", "daily_picks", 10.0, 1.0, None),
        (d1, "000002", "乙", "daily_picks", 20.0, 2.0, None),
    ])
    con.executemany("INSERT INTO stock_info VALUES (?,?)",
                    [("000001", "甲"), ("000002", "乙"), ("600000", "丙")])
    con.executemany("INSERT INTO daily_kline VALUES (?,?,?,?)", [
        ("000001", d1, 9.9, 10.0), ("000002", d1, 20.1, 20.0), ("600000", d1, 9.95, 10.0),
        ("000001", d2, 10.2, 11.0), ("000002", d2, 19.0, 18.0), ("600000", d2, 10.1, 10.5),
        ("000001", d5, 11.5, 12.0), ("000002", d5, 18.2, 17.0), ("600000", d5, 10.8, 10.9),
    ])
    for i in range(5):              # 10-20 ~ 10-24 连续 5 个交易日
        con.execute("INSERT INTO index_daily VALUES (?,?)",
                    [dt.date(2026, 10, 20 + i), "000001"])
    return con


def test_review_includes_t5_when_data_available():
    """T+5 分支：到 10-24（买入日 10-20 起第 5 个交易日）已满 5 日，必须出现并给出数字。

    甲 12.0/10.2 = +17.65%，乙 17.0/19.0 = -10.53% ⇒ 等权 +3.56%。
    （加 T+5 的理由见 build_review_html 注释：买入日普遍偏弱，T+3~T+5 多会收回，
      只看 T+1 会天天得出「策略不行」的错觉。）
    """
    html = build_review_html(_mem_con_with_index_daily(), asof=dt.date(2026, 10, 24))
    assert "持有 5 个交易日" in html, html
    assert "+3.56%" in html, html


def test_review_horizons_bounded_by_asof():
    """🔴 历史 asof 不得看到 asof 之后的行情：T+5 在 10-24 才到期。

    asof=10-20 时 index_daily 虽已有到 10-24 的日历，也不许渲染「持有 5 个交易日」。
    证伪力（2026-12-15 修复）：把 _horizon_block 的上界改回 ``cal[-1]``，本用例直接红。
    """
    html = build_review_html(_mem_con_with_index_daily(), asof=dt.date(2026, 10, 20))
    assert "上一批表现" in html, html
    assert "持有 5 个交易日" not in html, f"asof 之后的价格泄漏进 T+5: {html}"


def test_review_skips_symbols_without_close():
    """截止日收盘价缺失/非正（停牌无收盘或脏数据）的标的不计入批次。

    与停牌无开盘价同理：不能把 NaN 当 0 收益混进 n（会把「上涨 1/1」写成「1/2」）。
    证伪力：删掉 batch 查询的 ``kx.close > 0``，n 从 1 变 2，断言红。
    """
    con = _mem_con()
    con.execute("UPDATE daily_kline SET close = NULL "
                "WHERE symbol = '000002' AND trade_date = DATE '2026-10-20'")
    html = build_review_html(con, asof=dt.date(2026, 10, 20))
    assert "上涨 1/1" in html, html


def test_review_renders_without_index_daily():
    """index_daily 缺失时只跳过 T+5，不能把整封信弄挂（容错，不是可选优化）。"""
    html = build_review_html(_mem_con(), asof=dt.date(2026, 10, 20))
    assert "上一批表现" in html
    assert "持有 5 个交易日" not in html


def test_empty_csv_still_builds_empty_state_mail(monkeypatch, tmp_path, capsys):
    """空 CSV **不是异常**：要出「今日空仓」邮件，而不是 rc=1 静默不发。

    🔴 证伪力（2026-11-13 实测断链）：把末尾的 ``if df.empty: return 1`` 加回去，
    断言 ``rc == 0`` 与 ``out.exists()`` 全红 —— 那天 0 候选，整条邮件链就是这么断的。
    """
    import tools.daily_picks_mail as mail_mod

    # 只把输出目录换到 tmp，避免往 data_cache 里写测试产物
    monkeypatch.setattr(mail_mod, "DATA", tmp_path)

    csv = tmp_path / "daily_picks_20990101.csv"
    pd.DataFrame(columns=["code", "name", "industry", "close", "ret20",
                          "vr_pct", "amt20", "score"]).to_csv(
        csv, index=False, encoding="utf-8-sig")      # 只有表头，0 行

    rc = mail_mod.main(["--csv", str(csv), "--top", "15",
                        "--total", "0", "--min-picks", "5"])
    out = capsys.readouterr().out

    assert rc == 0, "空 CSV 不许当失败退出"
    html_path = tmp_path / "daily_picks_20990101.html"
    assert html_path.exists(), "空仓日也要产 HTML（邮件正文就用它）"
    html = html_path.read_text(encoding="utf-8")
    assert "今日空仓" in html and "不开新仓" in html
    assert "EMPTY=1" in out and "今日空仓" in out, f"SUBJECT/EMPTY 标记缺失: {out}"


# ══════════════════════════════════════════════════════════════════════
# 2026-11-20 新增：T+20 对照 + 「同类股」基准
# ══════════════════════════════════════════════════════════════════════


def _mem_con_t20():
    """20 个交易日 + index_daily：验证 T+20 分支能算出来。

    数字（买入价一律取 10-20 开盘）：
      甲 13.0/10.2 = +27.45%、乙 17.0/19.0 = -10.53% ⇒ 等权 +8.46%（T+20 收盘 11-08）
      第 5 个交易日（10-24）：甲 12.0/10.2 = +17.65%、乙 17.0/19.0 ⇒ 等权 +3.56%
    """
    con = duckdb.connect(":memory:")
    con.execute("""CREATE TABLE signal_records(
        signal_date DATE, symbol VARCHAR, name VARCHAR, source VARCHAR,
        signal_price DOUBLE, score DOUBLE, created_at TIMESTAMP)""")
    con.execute("CREATE TABLE daily_kline("
                "symbol VARCHAR, trade_date DATE, open DOUBLE, close DOUBLE)")
    con.execute("CREATE TABLE stock_info(symbol VARCHAR, name VARCHAR)")
    con.execute("CREATE TABLE index_daily(trade_date DATE, symbol VARCHAR)")

    d1 = dt.date(2026, 10, 19)
    con.executemany("INSERT INTO signal_records VALUES (?,?,?,?,?,?,?)", [
        (d1, "000001", "甲", "daily_picks", 10.0, 1.0, None),
        (d1, "000002", "乙", "daily_picks", 20.0, 2.0, None),
    ])
    con.executemany("INSERT INTO stock_info VALUES (?,?)",
                    [("000001", "甲"), ("000002", "乙"), ("600000", "丙")])
    con.executemany("INSERT INTO daily_kline VALUES (?,?,?,?)", [
        ("000001", d1, 9.9, 10.0),
        ("000001", dt.date(2026, 10, 20), 10.2, 11.0),
        ("000001", dt.date(2026, 10, 24), 11.5, 12.0),
        ("000001", dt.date(2026, 11, 8), 12.8, 13.0),
        ("000002", d1, 20.1, 20.0),
        ("000002", dt.date(2026, 10, 20), 19.0, 18.0),
        ("000002", dt.date(2026, 10, 24), 18.2, 17.0),
        ("000002", dt.date(2026, 11, 8), 17.2, 17.0),
        ("600000", dt.date(2026, 10, 20), 10.1, 10.5),
        ("600000", dt.date(2026, 10, 24), 10.8, 10.9),
        ("600000", dt.date(2026, 11, 8), 10.5, 11.0),
    ])
    for i in range(20):                     # 10-20 ~ 11-08 连续 20 个交易日
        con.execute("INSERT INTO index_daily VALUES (?,?)",
                    [dt.date(2026, 10, 20) + dt.timedelta(days=i), "000001"])
    return con


def test_review_includes_t20_when_matured():
    """T+20 必须是「策略持有窗口」那一行，且数字要对得上。

    🔴 证伪力：把 ``REVIEW_HORIZONS`` 改回 ``(5,)``，本用例直接红 ——
    而只看 T+1/T+5 正是「天天觉得策略不行」的根源（实测 H1 −0.06 / H5 −0.12 / H20 +0.15）。
    """
    html = build_review_html(_mem_con_t20(), asof=dt.date(2026, 11, 8))
    assert "持有 20 个交易日（策略设计持有期）" in html, html
    assert "持有 5 个交易日" in html
    part = [p for p in html.split("<br>") if "持有 20 个交易日" in p]
    assert part, html
    assert "+8.46%" in part[0], f"T+20 批次收益算错: {part[0]}"


def _mem_con_with_amount(liquid_amount=2e8, micro_amount=1e6):
    """带 ``amount`` 的库：用来验证「同类股」基准会按流动性筛掉微盘。

    信号日 10-19、买入日 10-20：
      甲 11.0/10.2 = +7.84%、乙 18.0/19.0 = -5.26% ⇒ 批次等权 +1.29%
      丙 10.5/10.1 = +3.96%（20 日均额 2 亿 ⇒ 同类）
      丁 14.0/10.0 = +40.00%（20 日均额 100 万 ⇒ 微盘，必须被剔出基准）
    ⇒ 同类基准 +3.96% ⇒ 超额 **-2.67%**；若退化成全市场则为 +11.64% ⇒ 超额 -10.35%
    """
    con = duckdb.connect(":memory:")
    con.execute("""CREATE TABLE signal_records(
        signal_date DATE, symbol VARCHAR, name VARCHAR, source VARCHAR,
        signal_price DOUBLE, score DOUBLE, created_at TIMESTAMP)""")
    con.execute("CREATE TABLE daily_kline("
                "symbol VARCHAR, trade_date DATE, open DOUBLE, close DOUBLE, amount DOUBLE)")
    con.execute("CREATE TABLE stock_info(symbol VARCHAR, name VARCHAR)")

    d1, d2 = dt.date(2026, 10, 19), dt.date(2026, 10, 20)
    con.executemany("INSERT INTO signal_records VALUES (?,?,?,?,?,?,?)", [
        (d1, "000001", "甲", "daily_picks", 10.0, 1.0, None),
        (d1, "000002", "乙", "daily_picks", 20.0, 2.0, None),
    ])
    con.executemany("INSERT INTO stock_info VALUES (?,?)",
                    [("000001", "甲"), ("000002", "乙"),
                     ("600000", "丙"), ("600001", "丁")])

    amt = {"000001": micro_amount, "000002": micro_amount,
           "600000": liquid_amount, "600001": micro_amount}
    hist = [dt.date(2026, 9, 28) + dt.timedelta(days=i) for i in range(21)]
    rows = []
    for sym, a in amt.items():
        for d in hist:                       # 21 根历史 → 窗口 n==21
            rows.append((sym, d, 1.0, 1.0, a))
        rows.append((sym, d1, 10.0, 10.0, a))
    rows += [
        ("000001", d2, 10.2, 11.0, micro_amount),
        ("000002", d2, 19.0, 18.0, micro_amount),
        ("600000", d2, 10.1, 10.5, liquid_amount),
        ("600001", d2, 10.0, 14.0, micro_amount),
    ]
    con.executemany("INSERT INTO daily_kline VALUES (?,?,?,?,?)", rows)
    return con


def test_review_benchmark_excludes_microcaps(monkeypatch):
    """基准必须只含「同类股」：微盘丁 +40% 不许拉高基准。

    🔴 证伪力：删掉 ``_market_avg`` 里的 ``IN (SELECT symbol FROM liq)``，
    超额会从 -2.67% 变成 -10.35%，本用例红。
    """
    import tools.daily_picks_mail as mail_mod
    monkeypatch.setattr(mail_mod, "LIQ_MIN_NAMES", 1)   # 测试库只有 1 只同类股

    html = build_review_html(_mem_con_with_amount(), asof=dt.date(2026, 10, 20))
    assert "同类(≥1亿)" in html, f"基准口径标签缺失: {html}"
    line = next(p for p in html.split("<br>") if "超额" in p)
    assert "-2.67%" in line, f"同类基准算错: {line}"
    assert "-10.35%" not in html, "微盘被算进基准了（漏了流动性过滤）"


def test_review_benchmark_label_visible_when_falling_back():
    """库缺 amount 时退回全市场，但**必须把口径印出来**（不许静默换基准）。

    两种口径在 20 日尺度上差 0.76pp，读者有权知道看的是哪一种。
    """
    html = build_review_html(_mem_con(), asof=dt.date(2026, 10, 20))
    assert "vs 全市场" in html, f"降级后未标口径: {html}"
    assert "vs 同类(≥1亿)" not in html, "降级后仍标成同类基准（口径标签在撒谎）"

