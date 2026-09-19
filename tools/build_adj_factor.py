"""构建后复权累积因子 adjust_factor（前复权改造第 3 步）。

核心公式
--------
对每个除权除息日 E（xdxr_event 中 category=1 的行，其 ex_date 即价格下跌当日）：

    C    = E 之前最后一个交易日的原始收盘价
    C'   = 理论除权价 = (C − 每股现金 + 配股价 × 每股配股) / (1 + 每股送转 + 每股配股)
    step = C / C'                       # >1，因为除权后价格变低

    adj[d] = ∏_{E ≤ d} step_E           # 后复权累积因子，单调不减

    qfq[d]       = raw[d] × adj[d] / adj[L]      # L = 该股票最新交易日
    qfq_volume[d]= raw_volume[d] × adj[L] / adj[d]
    amount       不变（成交额守恒）

为什么这样设计
--------------
前复权价格以「最新」为锚，任何一次新除权都会让整条历史全部改变 —— 所以
**不能存 qfq 价格**。adj 只由「已经发生的除权」决定，单调不减且旧值永不变，
只需为新交易日追加尾部；qfq 在读取时按当前 L 计算，永远是最新的，零维护。

关键简化：qfq 只依赖 d 到 L 之间的事件。早于数据起点的除权在 adj[d]/adj[L]
中抵消，因此 1990 年代那些不可靠的老记录不参与计算，不影响结果。

用法
----
    python tools/build_adj_factor.py            # 全量重建
    python tools/build_adj_factor.py --dry-run  # 只算不写（打印样本校验）
    python tools/build_adj_factor.py --no-calibrate  # 关闭限幅校准（只用理论公式）
    python tools/build_adj_factor.py --skip-calib 000564:2021-12-31
        # 人工标注：该除权日的简单公式口径是正确的，超阈值的残留属于真实市场
        # 行为，不是我们算错 → 不要校准。语义是「登记 + 本次生效」：写入
        # xdxr_calibration(manual=TRUE) 后，以后每次重建自动生效。可重复传。

限幅校准
--------
简单除权公式对**破产重整 / 债转股的资本公积转增**不适用：这类转增的股份用于
抵债或由投资人受让，交易所按加权平均价除权，而非按「送转比例」摊薄。直接用
简单公式会得到与当日实际价偏离 27%~41% 的理论除权价 —— 而这些股票多为 ST
（±5% 涨跌幅限制），物理上不可能，说明是我们算错而非市场行为。

判据：令 resid = C_obs / C' − 1（C_obs = 除权日当日原始收盘）。
若 |resid| > CALIB_THRESHOLD（25%，远高于任何单日涨跌幅限制）→ 判定交易所
实际口径 ≠ 简单公式，改用观测口径 step = C / C_obs，使除权日残留恰为 0、
前后序列连续。每次校准都记入 xdxr_calibration 备查。

人工标注（manual override）
--------------------------
自动判据会**误伤**：有些除权的简单公式口径本来就是对的，超阈值的残留是真实
市场行为（如 000564 在 2021-12-31 的 +28.0%）。这类在数值上与「交易所口径
不符」的 27.5% / 27.4% 无法区分 —— 25% 阈值在物理上分不开，只能靠人工标注。

机制（通用、可复用、不用硬编码排除名单）：
    xdxr_calibration.manual = TRUE 的 (symbol, ex_date) 即为「不要校准」白名单。
    compute_adj 命中时 step_used = step_theory（不改写因子），但仍产一条
    calibs 记录（resid 照常算），便于审计「哪些股票被人工标注、为什么」。
    全量重建写表时保留 manual=TRUE 与 note，因此**登记一次，每次重建都生效**。
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import numpy as np

# 除权日理论价与观测价的偏离超过此阈值 → 判定交易所口径与简单公式不符，改用观测口径。
# 25% 远高于 A 股任何单日涨跌幅限制（主板 10%、ST 5%、创业板/科创板 20%），
# 正常除权 + 涨跌停叠加也不可能触及，因此不会误伤真实市场行为。
CALIB_THRESHOLD = 0.25

# 人工标注（--skip-calib）写入 xdxr_calibration.note 的默认原因说明。
MANUAL_NOTE_DEFAULT = "人工标注：简单除权公式口径正确，残留为真实市场行为，不校准"


def norm_ex_date(d) -> str:
    """把 ex_date 归一成 'YYYY-MM-DD'（兼容 date / datetime / Timestamp / str）。

    除权日在不同调用方手里类型不一致（DuckDB DATE → datetime.date、
    pd.to_datetime → Timestamp、CLI → str），统一成字符串才能做集合匹配。
    """
    if hasattr(d, "strftime"):
        return d.strftime("%Y-%m-%d")
    return str(d)[:10]


def _is_manual_skip(skip_calib, symbol: str | None, ex_date) -> bool:
    """判断该除权事件是否被人工标注为「不要校准」。

    参数:
        skip_calib: set[tuple[str, str]]，元素形如 ("000564", "2021-12-31")；
                    None / 空集表示无标注（默认路径，行为与改造前完全一致）。
        symbol: 当前股票代码；为 None/空时退化为只按 ex_date 匹配。
        ex_date: 事件除权日，任意可归一化的日期类型。

    返回:
        True 表示该事件已被人工标注，compute_adj 不应改写其 step。
    """
    if not skip_calib:
        return False
    key = norm_ex_date(ex_date)
    if symbol:
        return (str(symbol).strip(), key) in skip_calib
    return any(k == key for _s, k in skip_calib)


def compute_adj(dates: np.ndarray, closes: np.ndarray,
                events: list[tuple], calibrate: bool = True,
                symbol: str = "", skip_calib: set[tuple[str, str]] | None = None):
    """dates: 升序 datetime64/date；closes: 原始收盘价；events: [(ex_date, cash_per10,
    share_per10, pg_price, pg10), ...]（升序）。

    calibrate=True 时对「理论除权价与当日实际收盘偏离 > CALIB_THRESHOLD」的事件
    改用观测口径 step（破产重整转增等交易所特殊除权口径）。

    symbol / skip_calib 是人工标注（manual override）通道：命中 (symbol, ex_date)
    时**强制用理论口径**（step_used = step_theory），但仍产一条 calibs 记录用于
    审计。两者默认取空值，不影响既有调用方。

    返回 (adj, applied, skipped, calibs)：
        adj     : 与 dates 等长的后复权累积因子数组
        applied : 已应用的除权事件数
        skipped : 跳过的事件数（数据前/末尾/无效价）
        calibs  : list[dict]，每次校准一条，字段 ex_date / c_prev / c_theory /
                  c_obs / step_theory / step_used / resid（人工标注时另含 manual=True）
    """
    n = len(dates)
    if n == 0:
        return np.ones(0, dtype=np.float64), 0, 0, []

    # 事件索引：第一个 >= E 的交易日位置
    steps = np.ones(n, dtype=np.float64)
    applied = 0
    skipped = 0
    calibs: list[dict] = []
    for ex_date, cash10, share10, pg_price, pg10 in events:
        idx = int(np.searchsorted(dates, ex_date, side="left"))
        if idx >= n:
            # 除权日在本股票数据末尾之后（如已公告未发生）→ 不产生已实现的价格变化
            skipped += 1
            continue
        # C = E 之前最后一个交易日的收盘价
        if idx == 0:
            skipped += 1
            continue
        c_prev = float(closes[idx - 1])
        if not np.isfinite(c_prev) or c_prev <= 0:
            skipped += 1
            continue
        cash_ps = (cash10 or 0.0) / 10.0
        s = (share10 or 0.0) / 10.0
        p = (pg10 or 0.0) / 10.0
        pg_p = pg_price or 0.0
        denom = 1.0 + s + p
        numer = c_prev - cash_ps + pg_p * p
        if denom <= 0 or numer <= 0:
            skipped += 1
            continue
        c_theory = numer / denom
        step = c_prev / c_theory
        if not np.isfinite(step) or step <= 0:
            skipped += 1
            continue

        # ── 限幅校准：理论除权价 vs 除权日当日实际收盘 ──
        # 人工标注优先：已登记「不要校准」的事件强制保留理论口径，但照常留痕。
        step_used = step
        manual = _is_manual_skip(skip_calib, symbol, ex_date)
        if manual:
            c_obs = float(closes[idx])
            if np.isfinite(c_obs) and c_obs > 0:
                calibs.append({
                    "ex_date": ex_date,
                    "c_prev": c_prev,
                    "c_theory": float(c_theory),
                    "c_obs": c_obs,
                    # 不校准 → step_used 就是理论值，两者相等可直接核对
                    "step_theory": float(step),
                    "step_used": float(step),
                    "resid": c_obs / c_theory - 1.0,
                    "manual": True,
                })
        elif calibrate:
            c_obs = float(closes[idx])
            if np.isfinite(c_obs) and c_obs > 0:
                resid = c_obs / c_theory - 1.0
                if abs(resid) > CALIB_THRESHOLD:
                    # 交易所实际除权口径与简单公式不符（破产重整转增/债转股等）
                    # → 用观测口径，令除权日残留恰好为 0，序列连续
                    step_used = c_prev / c_obs
                    if np.isfinite(step_used) and step_used > 0:
                        calibs.append({
                            "ex_date": ex_date,
                            "c_prev": c_prev,
                            "c_theory": float(c_theory),
                            "c_obs": c_obs,
                            "step_theory": float(step),
                            "step_used": float(step_used),
                            "resid": float(resid),
                        })
                    else:
                        step_used = step

        steps[idx] *= step_used
        applied += 1

    adj = np.cumprod(steps)
    return adj, applied, skipped, calibs


def _fmt_calib(c: dict, with_symbol: bool = True) -> str:
    """把一条校准记录格式化为一行（Top 10 打印用）。"""
    sym = f"{c['symbol']}  " if with_symbol and "symbol" in c else ""
    ex = c["ex_date"]
    ex_s = ex.strftime("%Y-%m-%d") if hasattr(ex, "strftime") else str(ex)
    tag = "  [人工标注·不校准]" if c.get("manual") else ""
    return (f"    {sym}{ex_s}  resid={c['resid'] * 100:+.1f}%  "
            f"c_prev={c['c_prev']:.4f}  c_theory={c['c_theory']:.4f}  "
            f"c_obs={c['c_obs']:.4f}  "
            f"step {c['step_theory']:.6f} → {c['step_used']:.6f}{tag}")


def _print_calibs(all_calibs: list[dict]) -> None:
    """打印校准汇总：事件总数 / 涉及股票数 / Top 10。"""
    if not all_calibs:
        print("\n校准（限幅）事件：0 条  —— 所有除权均符合简单公式口径")
        return
    syms = {c.get("symbol", "?") for c in all_calibs}
    print(f"\n校准（限幅）事件：{len(all_calibs):,} 条 / 涉及 {len(syms):,} 只股票 "
          f"（|resid| > {CALIB_THRESHOLD:.0%}，交易所口径 ≠ 简单公式）")
    n_manual = sum(1 for c in all_calibs if c.get("manual"))
    if n_manual:
        print(f"  其中人工标注（不校准）{n_manual} 条：简单公式口径正确，"
              f"残留为真实市场行为，保持理论 step")
    top = sorted(all_calibs, key=lambda c: -abs(c["resid"]))[:10]
    print("  Top 10（按 |resid| 降序）:")
    for c in top:
        print(_fmt_calib(c))


def _write_calibs(conn, all_calibs: list[dict], pd) -> None:
    """把校准记录写入 xdxr_calibration（全量重建：先清空再批量写入）。

    人工标注必须跨次重建存活：先快照现有的 manual 行，DELETE 之后回填 ——
    已产生记录的补 manual/note，本次没产生的补一条占位行，保证「登记一次、
    每次重建都生效」，不会被覆盖成 FALSE。
    """
    conn.execute(
        "CREATE OR REPLACE TEMP TABLE _calib_manual AS "
        "SELECT symbol, ex_date, note FROM xdxr_calibration WHERE manual"
    )
    conn.execute("BEGIN")
    try:
        conn.execute("DELETE FROM xdxr_calibration")
        if all_calibs:
            df = pd.DataFrame(all_calibs, columns=[
                "symbol", "ex_date", "c_prev", "c_theory", "c_obs",
                "step_theory", "step_used", "resid", "manual", "note",
            ])
            df["ex_date"] = pd.to_datetime(df["ex_date"]).dt.date
            # 未标注的行 manual=False；note 由下面的回填统一写入（避免 NaN 落库）
            df["manual"] = df["manual"].fillna(False).astype(bool)
            df["note"] = None
            conn.execute("INSERT INTO xdxr_calibration BY NAME SELECT * FROM df")
        # 回填人工标注：把 manual=TRUE 与 note 还给对应行
        conn.execute("""
            UPDATE xdxr_calibration x
               SET manual = TRUE, note = m.note
              FROM _calib_manual m
             WHERE x.symbol = m.symbol AND x.ex_date = m.ex_date
        """)
        # 已登记但本次未产生校准记录 → 补占位行，别让标注丢掉
        conn.execute("""
            INSERT INTO xdxr_calibration (symbol, ex_date, manual, note)
            SELECT m.symbol, m.ex_date, TRUE, m.note
              FROM _calib_manual m
             WHERE NOT EXISTS (SELECT 1 FROM xdxr_calibration x
                                WHERE x.symbol = m.symbol AND x.ex_date = m.ex_date)
        """)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    n = conn.execute("SELECT count(*) FROM xdxr_calibration").fetchone()[0]
    m = conn.execute("SELECT count(*) FROM xdxr_calibration WHERE manual").fetchone()[0]
    print(f"  已写入 xdxr_calibration {n:,} 行（其中人工标注 {m:,} 条）")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--sample", default="600519,300908,301237,000001",
                    help="dry-run 时打印这些股票的因子跳变样本")
    ap.add_argument("--no-calibrate", action="store_true",
                    help="关闭限幅校准（只用理论除权公式，不修正破产重整转增）")
    ap.add_argument("--skip-calib", action="append", default=[], metavar="SYM:YYYY-MM-DD",
                    help="人工标注该除权日不校准：写入 xdxr_calibration(manual=TRUE) "
                         "并在本次计算中生效，可重复传")
    ap.add_argument("--skip-note", default=MANUAL_NOTE_DEFAULT,
                    help="人工标注的原因说明（写入 xdxr_calibration.note）")
    args = ap.parse_args()
    do_calibrate = not args.no_calibrate

    from data.database import get_connection, _ensure_tables

    t0 = time.time()
    conn = get_connection()
    try:
        _ensure_tables(conn)

        # ── 人工标注：登记（持久化）+ 本次生效 ──
        # --skip-calib 的语义是「登记并生效」，所以即使在 --dry-run 下也写入标注表；
        # --dry-run 只阻止 adjust_factor / 校准表的全量重写。这样第 3 步不带
        # --skip-calib 重跑时，靠表里持久化的 manual 标记就能自动生效。
        reg: list[tuple[str, str]] = []
        for item in args.skip_calib:
            if ":" not in item:
                print(f"  ✗ --skip-calib 格式应为 SYM:YYYY-MM-DD，忽略：{item}")
                continue
            s, d = item.split(":", 1)
            reg.append((s.strip(), d.strip()[:10]))
        for s, d in reg:
            conn.execute(
                "INSERT OR REPLACE INTO xdxr_calibration "
                "(symbol, ex_date, manual, note) VALUES (?, ?, TRUE, ?)",
                [s, d, args.skip_note])
        if reg:
            print("  已登记人工标注：" + "，".join(f"{s}/{d}" for s, d in reg))

        # 生效集合 = 本次登记的 + 表中既有的持久化标注
        skip_calib: set[tuple[str, str]] = set(reg)
        for s, d in conn.execute(
                "SELECT symbol, ex_date FROM xdxr_calibration WHERE manual").fetchall():
            skip_calib.add((str(s).strip(), norm_ex_date(d)))
        if skip_calib:
            print(f"  人工标注生效 {len(skip_calib)} 条（保持理论口径，不校准）")

        # 原始收盘价
        print("读取原始收盘价 …")
        k = conn.execute(
            "SELECT symbol, trade_date, close FROM daily_kline ORDER BY symbol, trade_date"
        ).df()
        print(f"  {len(k):,} 行 / {k['symbol'].nunique():,} 只，耗时 {time.time()-t0:.0f}s")

        # 除权事件（只要 category=1：分红/送转/配股方案）
        ev = conn.execute(
            "SELECT symbol, ex_date, cash_per10, share_per10, pg_price, pg_per10 "
            "FROM xdxr_event WHERE category = 1 ORDER BY symbol, ex_date"
        ).df()
        print(f"  除权事件(category=1) {len(ev):,} 条 / {ev['symbol'].nunique():,} 只")

        ev_map: dict[str, list[tuple]] = {}
        for r in ev.itertuples(index=False):
            ev_map.setdefault(r.symbol, []).append(
                (r.ex_date, r.cash_per10, r.share_per10, r.pg_price, r.pg_per10)
            )

        rows: list[tuple] = []
        all_calibs: list[dict] = []
        stat = {"applied": 0, "skipped": 0, "with_event": 0, "no_event": 0}
        samples: dict[str, list] = {}

        for sym, g in k.groupby("symbol", sort=True):
            dates = g["trade_date"].to_numpy()
            closes = g["close"].to_numpy(dtype=np.float64)
            events = ev_map.get(sym, [])
            # 只保留晚于数据首日的事件（更早的在 adj[d]/adj[L] 中抵消）
            first = dates[0]
            events = [e for e in events if e[0] > first]
            adj, applied, skipped, calibs = compute_adj(
                dates, closes, events, calibrate=do_calibrate,
                symbol=sym, skip_calib=skip_calib)
            for c in calibs:
                c["symbol"] = sym
            all_calibs.extend(calibs)
            stat["applied"] += applied
            stat["skipped"] += skipped
            if applied:
                stat["with_event"] += 1
                if sym in args.sample.split(","):
                    # 记录因子发生变化的日期
                    chg = np.flatnonzero(np.diff(adj) != 0) + 1
                    samples[sym] = [(str(dates[i]), float(adj[i - 1]), float(adj[i]))
                                    for i in chg]
            else:
                stat["no_event"] += 1
            rows.extend((sym, d, float(a)) for d, a in zip(dates, adj))

        print(f"  因子行 {len(rows):,}；有除权 {stat['with_event']:,} 只 / "
              f"无除权 {stat['no_event']:,} 只；应用事件 {stat['applied']:,}，"
              f"跳过 {stat['skipped']:,}（数据前/末尾/无效）")
        print(f"  计算耗时 {time.time()-t0:.0f}s")

        _print_calibs(all_calibs)

        if args.dry_run:
            print("\n[dry-run] 因子跳变样本（除权日, 跳变前, 跳变后）:")
            for s, cs in samples.items():
                print(f"  {s}:")
                for d, a0, a1 in cs[-6:]:
                    print(f"    {d}  {a0:.6f} → {a1:.6f}  (step ×{a1/a0:.6f})")
            return 0

        print("\n写入 adjust_factor …")
        import pandas as pd
        conn.execute("BEGIN")
        try:
            conn.execute("DELETE FROM adjust_factor")
            # 用 DataFrame 整体装载（DuckDB replacement scan），
            # 比逐行 executemany 快两个数量级（6.1M 行：15min+ → 秒级）
            _CH = 1_000_000
            for i in range(0, len(rows), _CH):
                part = pd.DataFrame(rows[i:i + _CH],
                                    columns=["symbol", "trade_date", "factor"])
                part["trade_date"] = pd.to_datetime(part["trade_date"])
                conn.execute(
                    "INSERT INTO adjust_factor BY NAME SELECT * FROM part"
                )
                print(f"  写入 {min(i + _CH, len(rows)):,}/{len(rows):,}")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        n = conn.execute("SELECT count(*) FROM adjust_factor").fetchone()[0]
        s = conn.execute("SELECT count(DISTINCT symbol) FROM adjust_factor").fetchone()[0]
        print(f"  已写入 {n:,} 行 / {s:,} 只，总耗时 {time.time()-t0:.0f}s")

        # 单调性校验：adj 必须单调不减
        bad = conn.execute("""
            SELECT count(*) FROM (
                SELECT symbol, factor,
                       lag(factor) OVER (PARTITION BY symbol ORDER BY trade_date) AS pf
                FROM adjust_factor
            ) WHERE pf IS NOT NULL AND factor < pf - 1e-9
        """).fetchone()[0]
        print(f"  单调性校验：违反行数 = {bad}  {'✓' if bad == 0 else '✗'}")
        mx = conn.execute("SELECT max(factor) FROM adjust_factor").fetchone()[0]
        print(f"  最大因子 = {mx:.4f}")

        # 写入校准记录（全量重建 → 先清空再批量写入）
        _write_calibs(conn, all_calibs, pd)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
