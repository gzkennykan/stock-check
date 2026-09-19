"""用 AKShare 的 qfq 数据交叉验证本地前复权结果。

本地前复权完全由「TDX 原始价 + 本机 gbbq 除权事件」算出，全程不联网。
本脚本只用于**验证**其与外部口径是否一致，不参与生产数据链路。

判据
----
1) 相对误差：|本地 − akshare| / akshare，逐日统计
2) 锚点无关比值：close[d] / close[last_common_date] —— 剔除双方最新日期
   不一致带来的整体缩放，只考察**复权因子形状**是否正确

通过标准：平均相对误差 < 0.5%，最大 < 3%（个别老数据/特殊事件允许超差，需人工看）

用法
----
    python tools/verify_qfq.py                 # 默认抽样 40 只
    python tools/verify_qfq.py --n 20          # 抽样数量
    python tools/verify_qfq.py --symbols 600519,000001,300908
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def sina(sym: str) -> str:
    s = str(sym).strip().zfill(6)
    if s.startswith(("6", "5", "9")):
        return f"sh{s}"
    if s.startswith(("0", "3", "2")):
        return f"sz{s}"
    if s.startswith(("4", "8")):
        return f"bj{s}"
    return s


def pick_sample(conn, n: int) -> list[str]:
    """分层抽样：有送转 / 纯现金分红 / 无除权 三类都要覆盖。"""
    out: list[str] = []

    # 有送转（share_per10 > 0）
    r = conn.execute("""
        SELECT DISTINCT e.symbol FROM xdxr_event e
        JOIN daily_kline k ON k.symbol = e.symbol AND k.trade_date = e.ex_date
        WHERE e.category = 1 AND COALESCE(e.share_per10, 0) > 0
        ORDER BY e.symbol
    """).fetchall()
    split_ = [x[0] for x in r]
    out += split_[: max(1, n // 3)]

    # 纯现金分红（有事件但无送转）
    r = conn.execute("""
        SELECT DISTINCT e.symbol FROM xdxr_event e
        JOIN daily_kline k ON k.symbol = e.symbol AND k.trade_date = e.ex_date
        WHERE e.category = 1 AND COALESCE(e.share_per10, 0) = 0
          AND COALESCE(e.cash_per10, 0) > 0
        ORDER BY e.symbol
    """).fetchall()
    out += [x[0] for x in r][: max(1, n // 3)]

    # 无除权（因子恒为 1）
    r = conn.execute("""
        SELECT symbol FROM daily_kline
        WHERE symbol NOT IN (SELECT symbol FROM xdxr_event WHERE category = 1)
        GROUP BY symbol ORDER BY symbol
    """).fetchall()
    out += [x[0] for x in r][: max(1, n // 3)]

    # 去重并按代码排序，补足到 n
    seen, res = set(), []
    for s in out:
        if s not in seen:
            seen.add(s)
            res.append(s)
    if len(res) < n:
        r = conn.execute("SELECT symbol FROM daily_kline GROUP BY symbol ORDER BY symbol").fetchall()
        for (s,) in r:
            if s not in seen:
                seen.add(s)
                res.append(s)
            if len(res) >= n:
                break
    return sorted(res[:n])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=40)
    ap.add_argument("--symbols", default="")
    args = ap.parse_args()

    import pandas as pd
    from data.database import get_connection

    conn = get_connection()
    try:
        syms = ([s.strip() for s in args.symbols.split(",") if s.strip()]
                if args.symbols else pick_sample(conn, args.n))
    finally:
        conn.close()

    print(f"抽样 {len(syms)} 只: {syms}\n")
    import akshare as ak

    rows = []
    t0 = time.time()
    for i, sym in enumerate(syms, 1):
        try:
            ext = ak.stock_zh_a_daily(symbol=sina(sym), start_date="20210101",
                                      end_date="20261231", adjust="qfq")
        except Exception as e:
            rows.append({"symbol": sym, "status": f"akshare失败: {type(e).__name__}"})
            print(f"  [{i}/{len(syms)}] {sym}: akshare 失败 {type(e).__name__}")
            continue
        if ext is None or ext.empty:
            rows.append({"symbol": sym, "status": "akshare 无数据"})
            print(f"  [{i}/{len(syms)}] {sym}: akshare 无数据")
            continue

        ext = ext.copy()
        ext["date"] = pd.to_datetime(ext["date"]).dt.tz_localize(None)
        ext = ext.set_index("date")[["close"]].sort_index()
        ext.columns = ["ext_close"]

        conn = get_connection()
        try:
            loc = conn.execute(
                "SELECT trade_date, close FROM daily_kline WHERE symbol = ? "
                "ORDER BY trade_date", [sym]).df()
        finally:
            conn.close()
        if loc.empty:
            rows.append({"symbol": sym, "status": "本地无数据"})
            continue
        loc["trade_date"] = pd.to_datetime(loc["trade_date"])
        loc = loc.set_index("trade_date")[["close"]]
        loc.columns = ["loc_close"]

        j = loc.join(ext, how="inner")
        if len(j) < 30:
            rows.append({"symbol": sym, "status": f"重叠仅 {len(j)} 天"})
            print(f"  [{i}/{len(syms)}] {sym}: 重叠仅 {len(j)} 天")
            continue

        rel = ((j["loc_close"] - j["ext_close"]).abs() / j["ext_close"]) * 100
        # 锚点无关：以最后一个共同日为基准的比值
        last = j.index.max()
        rl = j["loc_close"] / j.loc[last, "loc_close"]
        re_ = j["ext_close"] / j.loc[last, "ext_close"]
        ratio_err = ((rl - re_).abs() / re_) * 100

        rows.append({
            "symbol": sym, "overlap": len(j),
            "mean_err%": round(float(rel.mean()), 4),
            "max_err%": round(float(rel.max()), 4),
            "ratio_mean_err%": round(float(ratio_err.mean()), 4),
            "ratio_max_err%": round(float(ratio_err.max()), 4),
            "status": "ok",
        })
        print(f"  [{i}/{len(syms)}] {sym}: 重叠 {len(j)} 天  "
              f"相对误差 均 {rel.mean():.3f}% / 最大 {rel.max():.3f}%  "
              f"锚点无关 均 {ratio_err.mean():.3f}% / 最大 {ratio_err.max():.3f}%")
        time.sleep(0.15)

    df = pd.DataFrame(rows)
    ok = df[df["status"] == "ok"]
    print("\n" + "=" * 70)
    print(f"成功比对 {len(ok)}/{len(syms)} 只，耗时 {time.time()-t0:.0f}s")
    if len(ok):
        print(f"相对误差：    平均 {ok['mean_err%'].mean():.4f}%   最大 {ok['max_err%'].max():.4f}%")
        print(f"锚点无关误差：平均 {ok['ratio_mean_err%'].mean():.4f}%   最大 {ok['ratio_max_err%'].max():.4f}%")
        bad = ok[(ok["ratio_max_err%"] > 3.0)]
        print(f"\n锚点无关最大误差 > 3% 的股票（需人工核对）: {len(bad)}")
        if len(bad):
            print(bad.to_string(index=False))
        verdict = "✓ 通过" if (ok["ratio_max_err%"].max() < 3.0
                              and ok["ratio_mean_err%"].mean() < 0.5) else "✗ 未达标"
        print(f"\n判定：{verdict}")
    if len(df) != len(ok):
        print("\n未参与比对：")
        print(df[df["status"] != "ok"].to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
