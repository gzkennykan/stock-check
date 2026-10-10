"""
每日数据同步模块：收盘后自动将数据库内全部股票的最新日线写入 DuckDB。

用法：
  python -m data.sync                    # 同步全部股票（仅最新交易日）
  python -m data.sync -n 5               # 同步最近 5 个交易日
  python -m data.sync -s 600036,000001   # 只同步指定股票
  python -m data.sync --since 2026-06-01 # 从指定日期起同步
  python -m data.sync --skip-closed      # 周六/周日直接跳过（计划任务用）

取数基准（2026-09-21 修复）：
  默认与 `-n N` 路径以「该股库内最新日」为基准，而不是「今天 - N 天」的日历窗口。
  原实现用日历窗口，导致周末/节假日把最近 N 天的旧数据整批取回，再逐字覆写
  库里已存在（本地 gbbq 前复权）的行，并把 source 从 tdx 改成 akshare —— 实测
  已污染 09-15~09-18 四个交易日。改用「库内最新日」后这些日期天然落在
  `> base` 之外（空集、不写），并顺带获得自愈能力：某只股票落后多日时会一次补齐。
"""
import pandas as pd
import time
from datetime import datetime, timedelta

# 批量写阈值：逐只 insert_kline → 每 N 只一次 insert_kline_batch（写路径收敛）。
_WRITE_BATCH_SIZE = 1000

# 🔴 空转熔断阈值：akshare 源逐只遍历全市场时，连续多少只「no_data」即判定
# 「本交易日全市场无新行情」（长假 / 停牌 / 当日尚未开市）并提前退出。
# 为什么需要它：每只之间有 time.sleep(0.15)，5000+ 只光等待就 ≥13 分钟，
# 长假期间每只都必然 no_data → 纯浪费。2026-10-01（国庆长假）实测踩到：
# 链路跑到 271/5235 仍无任何数据，按此速度需 20~40 分钟才肯罢休。
# 取值权衡：需显著大于「正常交易日开头的零星停牌股数量」（通常个位数），
# 又要远小于全市场 5000+，故取 50。任何一次拿到真数据都会清零计数器，
# 因此正常交易日不受影响（第 1 只有数据即清零）。
_NO_DATA_ABORT_STREAK = 50

# daily_kline 的「上游列契约」：从源 DataFrame 交给 insert_kline* 的列。
# 🔴 不得写成只含 OHLCV 的硬编码 5 列 —— akshare 的 stock_zh_a_daily 实际返回
#    date/open/high/low/close/volume/amount/outstanding_share/turnover，
#    旧版在此写死 5 列，把 amount（成交额/元）整列丢掉；再经 database.insert_kline*
#    的「df 无 amount 列 → 写 None」兜底，使所有 akshare 行 amount 恒为 NULL
#    （2026-10-10 实测污染 2026-09-15~09-18 / 09-28 共 20,717 行，
#      占 daily_kline 全表 NULL 的 100%）。回归守卫见
#      tests/test_sync_akshare_amount.py 与 tools/backfill_kline_amount.py。
_KLINE_SOURCE_COLS = ("open", "high", "low", "close", "volume", "amount")

# 🔴「静默失效」告警去重标志：若上游 akshare 改了列名导致 df 缺 amount，逐只打印
#    会刷 4700+ 行；本标志保证全进程只告警一次（这是本项目核心关切：静默失效）。
_AMOUNT_MISSING_WARNED = False


def _list_tracked_symbols(only_target: bool = True) -> list[str]:
    """获取数据库中已有的股票代码，默认只返回四大板块"""
    from .database import get_all_symbols, is_target_stock
    symbols = get_all_symbols()
    if only_target:
        symbols = [s for s in symbols if is_target_stock(s)]
    return symbols


def _list_target_symbols() -> list[str]:
    """仅获取四大板块股票代码"""
    from .database import get_all_symbols, is_target_stock
    return [s for s in get_all_symbols() if is_target_stock(s)]


def _get_latest_date_for_symbol(symbol: str) -> str | None:
    """获取某只股票在数据库中的最新日期"""
    from .database import get_connection
    conn = get_connection(read_only=True)
    try:
        r = conn.execute(
            "SELECT MAX(trade_date) FROM daily_kline WHERE symbol = ?", [symbol]
        ).fetchone()
        return str(r[0]) if r and r[0] else None
    finally:
        conn.close()


def is_closed_day(dt: datetime = None) -> bool:
    """粗判「非交易日」：**只排周六/周日，不含节假日**。

    全库目前没有节假日历（`ak.tool_trade_date_hist_sina` 未落表），所以节假日
    会返回 False（被当成交易日）。此时 akshare 步骤仍会执行，但因取数基准改用
    「该股库内最新日」而天然空集 —— 只浪费网络，不会写入任何数据。
    """
    dt = dt or datetime.now()
    return dt.weekday() >= 5


def _fetch_latest_from_akshare(symbol: str, since_date: str) -> pd.DataFrame | None:
    """用 AKShare 获取单只股票从 since_date 至今的日线（不含 since_date 当日）"""
    global _AMOUNT_MISSING_WARNED
    try:
        import akshare as ak

        # 新浪格式
        if symbol.startswith(("6", "5", "9")):
            sina = f"sh{symbol}"
        elif symbol.startswith(("0", "3", "2")):
            sina = f"sz{symbol}"
        else:
            return None

        today = datetime.now().strftime("%Y%m%d")
        raw = ak.stock_zh_a_daily(
            symbol=sina,
            start_date=since_date.replace("-", ""),
            end_date=today,
            adjust="qfq",
        )
        if raw.empty:
            return None

        df = raw.copy()
        df["date"] = pd.to_datetime(df["date"])
        df = df.set_index("date")

        # 🔴 按「上游列契约」取交集（而不是硬编码 OHLCV 5 列）：akshare 的
        #    stock_zh_a_daily 实际返回 date/open/high/low/close/volume/amount/
        #    outstanding_share/turnover。旧版在此写死 5 列，把 amount（成交额/元）
        #    整列丢掉 → 经 database.insert_kline*「无 amount 列写 None」兜底，使所有
        #    akshare 行 amount 恒 NULL。outstanding_share/turnover 不在 daily_kline
        #    表结构内，按契约排除。契约见 _KLINE_SOURCE_COLS。
        df = df[[c for c in _KLINE_SOURCE_COLS if c in df.columns]].sort_index()

        # 🔴「静默失效」告警（只打印一次）：上游若改了列名导致缺 amount，本批入库
        #    amount 将全为 NULL —— 这正是要防的「沉默失效」，必须可见。
        if "amount" not in df.columns and not _AMOUNT_MISSING_WARNED:
            _AMOUNT_MISSING_WARNED = True
            print("[sync][WARN] 上游 akshare 未返回 amount 列，本次入库 amount 将为 NULL；"
                  "请检查 akshare 版本/列名变化。")

        # 只取 since_date 之后的数据
        cutoff = pd.to_datetime(since_date)
        df = df[df.index > cutoff]

        return df if not df.empty else None
    except Exception:
        return None


def sync_daily(symbols: list[str] = None, n_days: int = 1,
               since_date: str = None, progress_cb=None,
               no_data_limit: int = _NO_DATA_ABORT_STREAK) -> dict:
    """
    增量同步日线数据到 DuckDB。

    参数：
        symbols:       股票代码列表，None=全部在库股票
        n_days:        同步最近 N 个交易日（现仅作「库内无该股数据」时的回退基准）
        since_date:    从指定日期起同步（覆盖 n_days；显式给出时原样作为取数基准）
        progress_cb:   可选回调 fn(current, total, symbol, status)
        no_data_limit: 🔴 空转熔断阈值 —— 连续多少只「no_data」即判定本交易日全市场无新
                       行情并提前退出。传 0 或负数表示**关闭熔断**（跑完全部，用于回填）。
                       默认 ``_NO_DATA_ABORT_STREAK``。设计理由见下方注释。

    返回：
        {"updated": int, "skipped": int, "errors": [...], "new_rows": int,
         "aborted_reason": str}   # 仅触发熔断时才有 aborted_reason
    """
    from .database import insert_kline, insert_kline_batch

    if symbols is None:
        symbols = _list_tracked_symbols()
    if not symbols:
        return {"updated": 0, "skipped": 0, "errors": ["数据库为空"], "new_rows": 0}

    # 确定起始日期
    if since_date:
        cutoff = since_date
    elif n_days > 1:
        cutoff = (datetime.now() - timedelta(days=n_days + 3)).strftime("%Y-%m-%d")
    else:
        cutoff = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d")

    total = len(symbols)
    result = {"updated": 0, "skipped": 0, "errors": [], "new_rows": 0}

    # 先收集待写 → 达到阈值批量写；updated / new_rows 在落盘成功后登记（见 _book）。
    pending: list[dict] = []

    # 🔴 空转熔断计数器：连续「无事发生」（skip / no_data）的股票数。
    # 一旦越过 no_data_limit 即判定「本交易日全市场无新行情」（长假 / 停牌 / 当日未开市），
    # 提前退出 —— 否则会逐只磨完 5000+ 次请求 × 0.15s ≥ 13 分钟纯等待，
    # 且长假期间每只都必然 no_data，属于纯浪费（实测 2026-10-01 长假踩到）。
    # 任何一次「真有数据」都会把它清零，故开市后不影响正常工作。
    idle_streak = 0

    def _book(batch: list[dict]) -> None:
        for rec in batch:
            result["updated"] += 1
            result["new_rows"] += rec["rows"]

    def _flush() -> None:
        """批量落盘 pending；批量失败回退逐只写以保留逐股错误粒度。"""
        if not pending:
            return
        batch = list(pending)
        pending.clear()
        try:
            insert_kline_batch(batch)
            _book(batch)
        except Exception:
            for rec in batch:
                try:
                    insert_kline(rec["symbol"], rec["df"], source="akshare")
                    _book([rec])
                except Exception as e2:
                    result["errors"].append(f"{rec['symbol']}: {e2}")

    for i, sym in enumerate(symbols):
        try:
            # 先检查是否需要更新
            latest = _get_latest_date_for_symbol(sym)
            if latest and latest >= datetime.now().strftime("%Y-%m-%d"):
                result["skipped"] += 1
                if progress_cb:
                    progress_cb(i + 1, total, sym, "skip")
                continue

            # 取数基准（🔴 日历无关）：
            #   显式 since_date → 尊重用户指定的起点（手工回填语义）；
            #   否则用「该股库内最新日」，而不是「今天 - N 天」的日历窗口。
            # 日历窗口会让周末/节假日把最近 N 天已存在的行整批取回并覆写，
            # 详见模块 docstring「取数基准」。latest 为 None（库内无该股）时回退 cutoff。
            base = since_date if since_date else (latest or cutoff)

            # 从 AKShare 拉取
            df = _fetch_latest_from_akshare(sym, base)
            if df is None or df.empty:
                result["skipped"] += 1
                if progress_cb:
                    progress_cb(i + 1, total, sym, "no_data")
                idle_streak += 1
                if no_data_limit > 0 and idle_streak >= no_data_limit:
                    result["aborted_reason"] = (
                        f"连续 {idle_streak} 只无数据（自 {sym} 起），判定本交易日全市场"
                        f"无新行情，提前退出（已处理 {i + 1}/{total} 只）"
                    )
                    break
                continue

            # 收集待写（行数在落盘成功后由 _book 计入 new_rows）
            n = len(df)
            idle_streak = 0  # 拿到真数据 → 熔断计数清零
            pending.append({"symbol": sym, "df": df, "source": "akshare", "rows": n})
            if len(pending) >= _WRITE_BATCH_SIZE:
                _flush()

            if progress_cb:
                progress_cb(i + 1, total, sym, f"+{n}")

            # 请求间隔，避免被封
            time.sleep(0.15)

        except Exception as e:
            result["errors"].append(f"{sym}: {e}")
            if progress_cb:
                progress_cb(i + 1, total, sym, "err")

    _flush()
    return result


def sync_from_tdx(vipdoc_path: str = None, symbols: list[str] = None,
                  full_import: bool = False) -> dict:
    """
    从通达信 .day 文件同步最新数据。

    参数：
        vipdoc_path: vipdoc 目录，不传自动探测
        symbols:     要同步的股票，None=全部（四大板块）
        full_import: True=全量导入（首次使用），False=增量（日常同步，秒级）

    返回：
        {"imported": int, "stocks": [...], "errors": [...]}
    """
    from .tdx_reader import import_vipdoc_to_db_incremental

    if vipdoc_path is None:
        from config import get_tdx_vipdoc_path
        detected = get_tdx_vipdoc_path()
        if detected:
            vipdoc_path = str(detected)
        else:
            return {"imported": 0, "stocks": [], "errors": ["未找到券商客户端目录"]}

    if full_import:
        # 🔴 已停用（2026-09-19）：`import_vipdoc_to_db_direct` 写入的是 **原始价**，
        # 而 `daily_kline` 自前复权改造（c9a0483）起物化的是 **前复权价**。
        # 直接调用会把全库 5,232 只的历史一次性覆盖成原始价 —— 除权跳空全部复现，
        # 且只有「当天有新除权」的股票会被 refresh_qfq 救回，其余静默报废。
        # 全库重灌必须走固定三步链（原始价 → 重算因子 → 物化前复权）：
        #     from data.qfq_pipeline import run_pipeline; run_pipeline()
        #     python -m data.qfq_pipeline            # CLI
        # 或 UI：数据库页 →「🔄 全量重建前复权」。
        raise ValueError(
            "sync_from_tdx(full_import=True) 已停用：直写 .day 原始价会报废 "
            "daily_kline 中物化的前复权价。请改用 data.qfq_pipeline.run_pipeline()"
            "（或 UI 的「🔄 全量重建前复权」按钮），它按 重灌原始价 → 重算 "
            "adjust_factor → 物化前复权 的固定顺序执行。"
        )
    return import_vipdoc_to_db_incremental(vipdoc_path, symbols, n_days=5)


# ══════════════════════════════════════════
# CLI
# ══════════════════════════════════════════

def _main():
    import argparse

    parser = argparse.ArgumentParser(description="每日数据同步工具")
    parser.add_argument("-n", "--days", type=int, default=1,
                        help="同步最近 N 个交易日（默认 1）")
    parser.add_argument("-s", "--symbols", type=str, default=None,
                        help="指定股票代码，逗号分隔，默认全部")
    parser.add_argument("--since", type=str, default=None,
                        help="从指定日期起同步 YYYY-MM-DD")
    parser.add_argument("--source", choices=["akshare", "tdx"], default="akshare",
                        help="数据源（默认 akshare）")
    parser.add_argument("--tdx-path", type=str, default=None,
                        help="通达信 vipdoc 路径（仅 --source=tdx 时有效）")
    parser.add_argument("--skip-closed", action="store_true",
                        help="周六/周日直接跳过 akshare 步骤（计划任务用；默认关闭）")
    parser.add_argument("--no-data-limit", type=int, default=_NO_DATA_ABORT_STREAK,
                        help=f"空转熔断：连续多少只 no_data 即判定无新行情并提前退出"
                             f"（默认 {_NO_DATA_ABORT_STREAK}；传 0 关闭熔断、跑完全部）")
    parser.add_argument("--backfill-qfq", action="store_true",
                        help="一次性前复权回填：拉取复权因子，本地合成前复权覆盖 daily_kline")
    parser.add_argument("--qfq-symbols", type=str, default=None,
                        help="指定回填的股票代码，逗号分隔（默认全部四大板块）")
    args = parser.parse_args()

    symbols = None
    if args.symbols:
        symbols = [s.strip() for s in args.symbols.split(",")]

    # ── 前复权回填（方案B）──
    if args.backfill_qfq:
        # backfill_qfq 已废弃：daily_kline 现在**物化的就是前复权价**（2026-09-19 改造），
        # 旧逻辑（拉取子 → 前复权=原始价/因子）会对已是前复权的数据二次缩放，越跑越错。
        print("=" * 60)
        print("  ⚠️ --backfill-qfq 已废弃")
        print("=" * 60)
        print()
        print("  daily_kline 自 2026-09-19 起存的**就是前复权价**，无需、也不能再回填。")
        print("  新除权发生后的增量刷新请改用：")
        print()
        print("      python tools/refresh_qfq.py                 # 增量刷新（日常）")
        print("      python tools/refresh_qfq.py --symbols 300908,301237")
        print("      python tools/refresh_qfq.py --all           # 全量重算")
        print()
        return

    print("=" * 60)
    print("  数据同步工具")
    print(f"  数据源: {args.source}  |  股票: {len(symbols) if symbols else '全部'}")
    print("=" * 60)
    print()

    if args.source == "tdx":
        result = sync_from_tdx(args.tdx_path, symbols)
        print(f"导入完成: {result['imported']} 行 ({len(result['stocks'])} 只股票)")
        if result["errors"]:
            print(f"错误 ({len(result['errors'])}):")
            for e in result["errors"][:5]:
                print(f"  {e}")
    elif args.skip_closed and is_closed_day():
        # 非交易日（周末）不会有新 K 线，而 akshare 步骤要为 ~5,200 只各发一次
        # HTTP 请求（纯浪费，且易被数据源限流）。--skip-closed 默认关闭，
        # 只有计划任务路径（sync_daily.bat）会传。
        print(f"⏸ 今天 {datetime.now():%Y-%m-%d} 是周末（非交易日），"
              f"按 --skip-closed 跳过 akshare 步骤。")
    else:
        result = sync_daily(
            symbols, n_days=args.days, since_date=args.since,
            progress_cb=lambda c, t, s, st:
                print(f"  [{c}/{t}] {s}  {st}"),
            no_data_limit=args.no_data_limit,
        )
        print()
        print(f"✅ 更新: {result['updated']} 只  |  "
              f"跳过: {result['skipped']} 只  |  "
              f"新增: {result['new_rows']} 行")
        if result.get("aborted_reason"):
            print(f"⏭ 提前退出（空转熔断）：{result['aborted_reason']}")
        if result["errors"]:
            print(f"⚠️ 错误 ({len(result['errors'])}):")
            for e in result["errors"][:5]:
                print(f"  {e}")

    # 显示最终状态
    from .database import get_db_stats
    stats = get_db_stats()
    print(f"\n📊 数据库状态: {stats['stock_count']} 只, "
          f"{stats['total_rows']:,} 行, "
          f"最新: {stats['max_date']}")


if __name__ == "__main__":
    _main()
