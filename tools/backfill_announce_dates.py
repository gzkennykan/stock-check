"""财务数据「实际披露日」回填工具 —— 给 ``financial_data`` 存量行补 ``announce_date``（PIT）。

背景（为什么要这个工具）
------------------------
``financial_data`` 过去只有 ``report_period``（报告期，如 ``2026-06-30``），没有「这份财报
**何时**公开可得」的信息。PIT（point-in-time）回测必须知道披露日，否则会把 2026-06-30 的
报告期当成本地在 2026-07-01 就已知 —— 而真实披露日在 8 月底，构成**未来函数**。

本工具用巨潮「预约披露」整市场表 ``ak.stock_report_disclosure`` 一次拿到全市场各报告期的
``实际披露`` 日，回填存量行。接口实测（任务 ①-2 第一步）：``market='沪深京'`` +
``period='2026半年报'`` → ~5548 行，列 ``[股票代码, 股票简称, 首次预约, 初次变更, 二次变更,
三次变更, 实际披露]``；``600000`` → ``2026-08-28``（与东财 ``RPT_PUBLIC_BS_APPOIN``、
``stock_yjbb_em`` 三源一致）。

幂等口径（重要）
----------------
**只补 NULL**：仅更新 ``announce_date IS NULL OR announce_date = ''`` 的行；**已有值一律不动**
⇒ 重复运行零写入，天然幂等。若确需强制刷新已有值，显式传 ``--overwrite``。

批量优先
--------
按 ``report_period`` 分组，**每期只调一次**整市场接口（~5500 行），而不是逐只调用。

失败响亮（不得静默）
--------------------
* 库不存在 / 参数错误 → 退出码 ``2``；
* 库被独占（``WinError 32`` / ``IOException``，Streamlit/同步任务占用）→ 退出码 ``2``，并
  **明确提示**「库被占用，请先关闭占用进程」；**绝不**静默跳过，**绝不**改用只读连接去写。
* 某报告期披露表取不到 → 记为该期失败，继续处理其余期，整体退出码 ``4``（部分失败）。

用法
----
    python tools/backfill_announce_dates.py --dry-run        # 只打印将要更新的行
    python tools/backfill_announce_dates.py                  # 真正回填（只补 NULL）
    python tools/backfill_announce_dates.py --overwrite      # 强制覆盖已有值
    python tools/backfill_announce_dates.py --db copy.duckdb # 指向副本库
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# ─────────────────────────── 退出码 ───────────────────────────
EXIT_OK = 0          # 全部成功（含「无 NULL 可补 / 全部跳过」）
EXIT_ENV = 2         # 参数 / 环境错误（库不存在、库被独占、读失败）
EXIT_PARTIAL = 4     # 部分失败（有报告期取不到披露表，但整体跑完）

#: 回填 SQL：按 (symbol, report_period) 关联，**只写 NULL / 空串**（幂等）。
#: 显式列名、``UPDATE ... FROM``，遵循本仓「一律显式列名」约定。
_UPDATE_SQL = """
UPDATE financial_data
SET announce_date = upd.announce_date
FROM upd_df AS upd
WHERE financial_data.symbol = upd.symbol
  AND financial_data.report_period = upd.report_period
  AND (financial_data.announce_date IS NULL OR financial_data.announce_date = '')
"""

#: 强制覆盖用 SQL（--overwrite）：不设 NULL 条件。
_UPDATE_SQL_FORCE = """
UPDATE financial_data
SET announce_date = upd.announce_date
FROM upd_df AS upd
WHERE financial_data.symbol = upd.symbol
  AND financial_data.report_period = upd.report_period
"""


# ─────────────────────────── 纯函数（可单测的核心逻辑） ───────────────────────────

def period_key_from_report_period(report_period: str) -> str | None:
    """报告期 ``'2026-06-30'`` → 巨潮 period 名 ``'2026半年报'``（未知季末返回 ``None``）。

    映射：``0331→{y}一季``、``0630→{y}半年报``、``0930→{y}三季``、``1231→{y}年报``。
    """
    rp = str(report_period or "")
    if len(rp) != 10:
        return None
    suffix = {"03-31": "一季", "06-30": "半年报",
              "09-30": "三季", "12-31": "年报"}.get(rp[5:])
    return f"{rp[:4]}{suffix}" if suffix else None


def build_announce_map(disclosure: pd.DataFrame) -> dict[str, str]:
    """巨潮披露表 → ``{6 位代码: 'YYYY-MM-DD'}``（**纯函数**，不碰库）。

    ``实际披露`` 为空 / NaT 的股票**不进表**（查不到即视为缺失）。
    """
    out: dict[str, str] = {}
    if disclosure is None or disclosure.empty:
        return out
    if "股票代码" not in disclosure.columns or "实际披露" not in disclosure.columns:
        return out
    for code, val in zip(disclosure["股票代码"].astype(str), disclosure["实际披露"]):
        if val is None or pd.isna(val):
            continue
        out[code.strip().zfill(6)] = pd.to_datetime(val).strftime("%Y-%m-%d")
    return out


def _is_blank(v) -> bool:
    """判断 ``announce_date`` 是否为空（None / NaT / 空串）。"""
    if v is None:
        return True
    try:
        if pd.isna(v):
            return True
    except (TypeError, ValueError):
        pass
    return str(v).strip() == ""


def pick_updates(rows: pd.DataFrame, announce_map: dict[tuple[str, str], str],
                 overwrite: bool = False) -> list[tuple[str, str, str]]:
    """决定本次要写入的更新行（**纯函数**）。

    :param rows: 含 ``symbol`` / ``report_period`` / ``announce_date`` 的存量行。
    :param announce_map: ``{(6 位代码, report_period): 'YYYY-MM-DD'}``。
    :param overwrite: ``False``（默认，幂等）时**只补空值**；``True`` 时覆盖已有值。
    :return: ``[(symbol, report_period, announce_date), ...]``（仅含能查到披露日的行）。
    """
    updates: list[tuple[str, str, str]] = []
    for _, r in rows.iterrows():
        sym = str(r["symbol"]).strip().zfill(6)
        rp = str(r["report_period"])
        if not overwrite and not _is_blank(r.get("announce_date")):
            continue                          # 幂等：已有值不动
        d = announce_map.get((sym, rp))
        if d:
            updates.append((sym, rp, d))
    return updates


# ─────────────────────────── IO ───────────────────────────

def _default_db() -> Path:
    """默认库路径（延迟导入 config，避免 import 期副作用）。"""
    try:
        import config
        return Path(config.DB_PATH)
    except Exception:  # noqa: BLE001 - 极端环境退化到约定路径
        return _ROOT / "data_cache" / "stock_system.duckdb"


def _reconfigure_stdout() -> None:
    """把 stdout/stderr 强制为 UTF-8（本机代码页非 UTF-8，中文否则乱码）。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def _parse_args(argv):
    """解析命令行参数。"""
    ap = argparse.ArgumentParser(
        prog="backfill_announce_dates.py",
        description="给 financial_data 存量行回填实际披露日 announce_date（PIT）。",
    )
    ap.add_argument("--dry-run", action="store_true", help="只打印将要更新的行，不写库")
    ap.add_argument("--overwrite", action="store_true",
                    help="强制覆盖已有 announce_date（默认只补 NULL，幂等）")
    ap.add_argument("--db", default="", help="目标库路径（默认生产库；可指向副本）")
    return ap.parse_args(argv)


def _fetch_announce_map(report_periods, *, load_disclosure) -> tuple[dict, list[str]]:
    """逐报告期取整市场披露表并合成映射表（**取数可注入**）。

    :param report_periods: 待处理的报告期列表（``'YYYY-MM-DD'``）。
    :param load_disclosure: ``period_key -> DataFrame | None`` 的取数函数（注入点）。
    :return: ``(announce_map, failed_periods)``；``announce_map`` 的键为
        ``(6 位代码, report_period)``。
    """
    announce_map: dict[tuple[str, str], str] = {}
    failed: list[str] = []
    for rp in report_periods:
        key = period_key_from_report_period(rp)
        if key is None:
            print(f"[warn] 报告期 {rp} 不是已知季末（0331/0630/0930/1231），跳过。",
                  file=sys.stderr)
            failed.append(rp)
            continue
        disclosure = load_disclosure(key)
        if disclosure is None:
            print(f"[warn] 报告期 {rp}（period={key}）披露表获取失败，跳过该期。",
                  file=sys.stderr)
            failed.append(rp)
            continue
        amap = build_announce_map(disclosure)
        for code, date in amap.items():
            announce_map[(code, rp)] = date
        print(f"[fetch] 报告期 {rp}（period={key}）：披露表 {len(disclosure)} 行，"
              f"有效披露日 {len(amap)} 条。")
    return announce_map, failed


def main(argv=None) -> int:
    """CLI 入口：返回 ``0`` / ``2`` / ``4``。"""
    args = _parse_args(argv)
    _reconfigure_stdout()

    import duckdb

    db_path = Path(args.db) if args.db else _default_db()
    if not db_path.exists():
        print(f"[err] 数据库不存在：{db_path}", file=sys.stderr)
        return EXIT_ENV

    # 🔴 库被独占 → 响亮失败，绝不静默跳过、绝不改用只读连接去写。
    try:
        con = duckdb.connect(str(db_path), read_only=False)
    except Exception as e:  # noqa: BLE001 - 含 WinError 32 / IOException
        print(f"[err] 无法以读写模式打开数据库（很可能被独占）：{db_path}\n"
              f"      {type(e).__name__}: {e}\n"
              f"      请先关闭占用该库的进程（Streamlit / 数据同步任务等）后重试。",
              file=sys.stderr)
        return EXIT_ENV

    try:
        from data.database import _ensure_tables
        from data.fundamental import _load_disclosure

        # 确保 announce_date 列存在（老库迁移；本工具不改 database.py，仅调用迁移）。
        _ensure_tables(con)

        rows = con.execute(
            "SELECT symbol, report_period, announce_date FROM financial_data").df()
        if rows is None or rows.empty:
            print("[backfill] financial_data 无数据，无需回填。")
            return EXIT_OK

        report_periods = sorted({str(p) for p in rows["report_period"].tolist()})
        print(f"[backfill] 目标库: {db_path}")
        print(f"[backfill] financial_data 存量 {len(rows)} 行，"
              f"报告期 {len(report_periods)} 个：{', '.join(report_periods)}"
              f"{'  [DRY-RUN]' if args.dry_run else ''}"
              f"{'  [OVERWRITE]' if args.overwrite else ''}")

        announce_map, failed = _fetch_announce_map(
            report_periods, load_disclosure=_load_disclosure)
        updates = pick_updates(rows, announce_map, overwrite=args.overwrite)

        print(f"[backfill] 待更新 {len(updates)} 行"
              f"（口径：{'覆盖已有值' if args.overwrite else '只补 NULL'}）。")
        for sym, rp, d in updates[:20]:
            print(f"    {sym}  {rp}  ->  {d}")
        if len(updates) > 20:
            print(f"    ...（其余 {len(updates) - 20} 行略）")

        if args.dry_run:
            print("[backfill] DRY-RUN：未写入任何数据。")
            return EXIT_PARTIAL if failed else EXIT_OK

        written = 0
        if updates:
            upd_df = pd.DataFrame(updates, columns=["symbol", "report_period", "announce_date"])
            con.register("upd_df", upd_df)
            try:
                con.execute("BEGIN")
                try:
                    con.execute(_UPDATE_SQL_FORCE if args.overwrite else _UPDATE_SQL)
                    con.execute("COMMIT")
                except Exception:
                    con.execute("ROLLBACK")
                    raise
            finally:
                con.unregister("upd_df")
            written = len(updates)
            con.execute("CHECKPOINT")

        n_null_left = con.execute(
            "SELECT COUNT(*) FROM financial_data "
            "WHERE announce_date IS NULL OR announce_date = ''").fetchone()[0]
        print(f"[backfill] 完成：写入 {written} 行；仍缺披露日 {n_null_left} 行。"
              f"退出码 {EXIT_PARTIAL if failed else EXIT_OK}。")
        return EXIT_PARTIAL if failed else EXIT_OK
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit(main())
