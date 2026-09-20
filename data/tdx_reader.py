"""
通达信 (TDX) .day 日K线二进制文件解析器

格式说明（每条记录 32 字节）:
  struct: <IIIIIfII  (小端序)
  - date:   uint32  日期 YYYYMMDD
  - open:   uint32  开盘价 * 100
  - high:   uint32  最高价 * 100
  - low:    uint32  最低价 * 100
  - close:  uint32  收盘价 * 100
  - amount: float32  成交额 (元)
  - volume: uint32  成交量 (股)
  - rsv:    uint32  保留位

文件路径约定:
  vipdoc/sh/lday/sh600036.day  → 沪市A股 600036
  vipdoc/sz/lday/sz000001.day  → 深市A股 000001
  vipdoc/bj/lday/bj8xxxxx.day  → 北交所
"""
import json
import os
import struct
import tempfile
import pandas as pd
from pathlib import Path
from datetime import datetime

# TDX 日线单条记录: 8个字段 × 4字节 = 32字节
TDX_DAY_FORMAT = "<IIIIIfII"
TDX_DAY_SIZE = struct.calcsize(TDX_DAY_FORMAT)  # 32

# 批量写阈值：把「逐只一次 INSERT」收敛为每 N 只一次批量写（insert_kline_batch）。
# 一次全量约 5,232 只 → 从 ~5232 条独立语句降到 ~6 条。取值 1000 兼顾内存与收益。
_WRITE_BATCH_SIZE = 1000


def parse_day_file(file_path: Path) -> pd.DataFrame | None:
    """
    解析单个 .day 文件，返回标准 OHLCV DataFrame。
    """
    return _parse_day_bytes(file_path.read_bytes(), file_path.name)


def parse_day_file_tail(file_path: Path, n_records: int = 5) -> pd.DataFrame | None:
    """
    仅读取 .day 文件末尾 N 条记录（增量同步用，毫秒级）。
    默认取最后 5 条，覆盖最近一周交易日。
    """
    fsize = file_path.stat().st_size
    if fsize == 0:
        return None

    # 确保文件大小对齐 32 字节边界，忽略末尾不完整记录
    aligned_size = (fsize // TDX_DAY_SIZE) * TDX_DAY_SIZE
    if aligned_size == 0:
        return None

    # 只读末尾 N 条 × 32 字节（多读一条防止对齐问题）
    read_size = min(aligned_size, (n_records + 1) * TDX_DAY_SIZE)
    with open(file_path, "rb") as fh:
        fh.seek(aligned_size - read_size)
        tail_bytes = fh.read(read_size)
    return _parse_day_bytes(tail_bytes, file_path.name)


def _parse_day_bytes(raw: bytes, name: str = "") -> pd.DataFrame | None:
    """解析 .day 二进制数据块，返回 OHLCV DataFrame"""
    if len(raw) == 0:
        return None

    if len(raw) % TDX_DAY_SIZE != 0:
        raise ValueError(
            f"{name}: 文件大小 {len(raw)} 不是 {TDX_DAY_SIZE} 的整数倍，格式异常"
        )

    num_records = len(raw) // TDX_DAY_SIZE
    records = []
    for i in range(num_records):
        offset = i * TDX_DAY_SIZE
        chunk = raw[offset:offset + TDX_DAY_SIZE]
        try:
            date, op, hi, lo, cl, amt, vol, _ = struct.unpack(TDX_DAY_FORMAT, chunk)
        except struct.error:
            continue  # 忽略损坏的记录

        # 跳过无效记录
        if date < 19900101 or date > 20991231 or op == 0:
            continue

        # 价格合理性校验：A股价格应在 0.01 ~ 20000 之间
        # 过高/过低通常是字节对齐错误导致的脏数据
        divisor = 100.0
        prices = [op / divisor, hi / divisor, lo / divisor, cl / divisor]
        if any(p <= 0 or p > 20000 for p in prices):
            continue
        # OHLC 逻辑校验：high >= low, high >= open/close, low <= open/close
        if hi < lo or hi < op or hi < cl or lo > op or lo > cl:
            continue

        records.append({
            "date": date,
            "open": op / 100.0,
            "high": hi / 100.0,
            "low": lo / 100.0,
            "close": cl / 100.0,
            "amount": amt,
            "volume": vol,
        })

    if not records:
        return None

    df = pd.DataFrame(records)
    df["trade_date"] = pd.to_datetime(df["date"].astype(str), format="%Y%m%d")
    df = df.set_index("trade_date")
    df = df[["open", "high", "low", "close", "volume", "amount"]].sort_index()
    return df


def parse_filename(file_name: str) -> tuple[str, str] | None:
    """
    从 TDX 文件名提取市场和代码。

    示例:
        sh600036.day → ("sh", "600036")
        sz000001.day → ("sz", "000001")
        bj830799.day → ("bj", "830799")
    """
    name = Path(file_name).stem  # 去扩展名
    if len(name) < 3:
        return None
    market = name[:2]  # sh / sz / bj
    symbol = name[2:]
    if market in ("sh", "sz", "bj") and symbol.isdigit() and len(symbol) == 6:
        return market, symbol
    return None


def resolve_day_file(vipdoc_root: str | Path, symbol: str) -> tuple[str, Path] | None:
    """把 6 位代码解析为「正确的市场 + .day 文件路径」。

    🔴 绝不能按 ("sh", "sz", "bj") 顺序取第一个存在的文件：
    sh 目录下的 000xxx 是**上证指数系列**（000001=上证指数、000300=沪深300…），
    与深市主板个股代码完全同形。实测：

        000681 → sh000681 是上证指数（1875.47 点） / sz000681 是视觉中国（16.32 元）
        000009 → sh000009 是指数（6900.72）      / sz000009 是中国宝安（7.00 元）
        000682 → sh000682 是指数（2685.10）      / sz000682 是东方电子（10.72 元）
        000905 → sh000905 是指数（7799.61）      / sz000905 是厦门港务（9.40 元）

    顺序取「第一个存在的」会把指数点位写进股票 K 线（2026-09-19 实际发生，
    污染 4 只股票共 4,984 行，并使 000681 的 adjust_factor 被误删 1,193 行）。

    正确做法：先用 is_target_stock(symbol, market) 按「市场 + 前缀」筛出候选
    市场，再取该市场的文件。与 rebuild_kline_from_tdx / import_vipdoc_to_db
    的过滤口径一致（北交所当前不纳入）。

    返回:
        (market, path)；无匹配市场或无文件时返回 None
    """
    from .database import is_target_stock

    vipdoc = Path(vipdoc_root)
    sym = str(symbol).strip().zfill(6)
    for mkt in ("sh", "sz", "bj"):
        if not is_target_stock(sym, mkt):
            continue
        cand = vipdoc / mkt / "lday" / f"{mkt}{sym}.day"
        if cand.exists():
            return mkt, cand
    return None


def scan_vipdoc(vipdoc_root: str | Path) -> list[dict]:
    """
    扫描通达信 vipdoc 目录，找到所有 .day 文件。

    参数:
        vipdoc_root: vipdoc 目录路径，如 C:/zd_zxzq_gm/vipdoc

    返回:
        [{"market": "sh", "symbol": "600036", "path": Path,
          "size": int, "mtime_ns": int, "estimated_rows": int}, ...]

    注：`mtime_ns` 与 `size` 组成文件指纹，供增量同步「无变化短路」做变更检测
        （见 import_vipdoc_to_db_incremental）。二者取自同一次 stat，不额外开销。
    """
    vipdoc = Path(vipdoc_root)
    if not vipdoc.exists():
        return []

    files = []
    for sub in ["sh/lday", "sz/lday", "bj/lday", "ds/lday"]:
        lday_dir = vipdoc / sub
        if not lday_dir.is_dir():
            continue
        for f in sorted(lday_dir.glob("*.day")):
            parsed = parse_filename(f.name)
            if parsed is None:
                continue
            market, symbol = parsed
            st = f.stat()  # 一次 stat 同时拿 size 与 mtime，供变更检测
            file_size = st.st_size
            files.append({
                "market": market,
                "symbol": symbol,
                "path": f,
                "size": file_size,
                "mtime_ns": st.st_mtime_ns,
                "estimated_rows": file_size // TDX_DAY_SIZE,
            })

    return files


def import_vipdoc_to_db(vipdoc_root: str | Path,
                        symbols: list[str] = None,
                        progress_callback=None) -> dict:
    """
    扫描 vipdoc 目录下的 .day 文件，解析并导入 DuckDB。

    参数:
        vipdoc_root: vipdoc 目录路径
        symbols:     要导入的股票代码列表，None=全部
        progress_callback: 可选回调 fn(current, total, symbol)

    返回:
        {"imported": 行数, "stocks": [...], "errors": [...]}
    """
    from .database import insert_kline, is_target_stock
    from .fetcher import _detect_source

    # 这里需要用绝对导入避免循环问题
    import importlib
    db = importlib.import_module("data.database")

    all_files = scan_vipdoc(vipdoc_root)

    if symbols:
        all_files = [f for f in all_files if f["symbol"] in symbols]

    # 🔴 按「市场 + 前缀」过滤，丢弃指数/基金/债券：
    # sh 目录的 000xxx 是上证指数系列，与深市主板个股同形，只看前缀会撞码污染。
    all_files = [f for f in all_files if is_target_stock(f["symbol"], f.get("market"))]

    if not all_files:
        return {"imported": 0, "stocks": [], "errors": ["未找到 .day 文件"]}

    result = {"imported": 0, "stocks": [], "errors": []}
    total = len(all_files)

    # 先解析收集，达到阈值再批量写（复用已有 insert_kline_batch），
    # 把「逐只一次 INSERT」收敛为每 N 只一次，写路径等价、语句数大幅下降。
    pending: list[dict] = []

    def _book(batch: list[dict]) -> None:
        """登记已成功落盘的一批：累计行数 + 逐只明细。"""
        for rec in batch:
            result["imported"] += rec["rows"]
            result["stocks"].append({
                "symbol": rec["symbol"],
                "market": rec["market"],
                "rows": rec["rows"],
                "start": rec["start"],
                "end": rec["end"],
            })

    def _flush() -> None:
        """批量落盘 pending。

        与逐只 insert_kline 等价：写入行数 / source / 主键「新值覆盖旧值」语义一致。
        批量失败时回退逐只写，保留「单只出错不影响其余」的逐股错误粒度。
        """
        if not pending:
            return
        batch = list(pending)
        pending.clear()
        try:
            db.insert_kline_batch(batch)
            _book(batch)
        except Exception:
            for rec in batch:
                try:
                    db.insert_kline(rec["symbol"], rec["df"], source="tdx")
                    _book([rec])
                except Exception as e2:
                    result["errors"].append(f"{rec['symbol']}: {e2}")

    for idx, finfo in enumerate(all_files):
        sym = finfo["symbol"]
        try:
            df = parse_day_file(finfo["path"])
            if df is None:
                result["errors"].append(f"{sym}: 文件为空或格式异常")
                continue

            pending.append({
                "symbol": sym,
                "df": df,
                "source": "tdx",
                "market": finfo["market"],
                "rows": len(df),
                "start": str(df.index.min().date()),
                "end": str(df.index.max().date()),
            })
            if len(pending) >= _WRITE_BATCH_SIZE:
                _flush()

        except Exception as e:
            result["errors"].append(f"{sym}: {e}")

        if progress_callback:
            progress_callback(idx + 1, total, sym)

    _flush()
    return result


# ══════════════════════════════════════════
# 增量同步「无变化短路」指纹缓存
# ══════════════════════════════════════════
# 为什么用 JSON 文件（data_cache/tdx_scan_cache.json）而非 DuckDB 表：
#   1) 指纹是「可再生的派生元数据」，不是业务数据 —— 放文件里不必进库、不进 schema；
#   2) 写 DuckDB 需要拿写锁，而启动期刻意只做只读访问；若把缓存写进 DuckDB，同步扫描
#      阶段就会变成「渲染期同时写库」，破坏单写者约定；
#   3) JSON 可原子替换（临时文件 + os.replace），并可用 version 字段整体失效，简单可靠。
_SCAN_CACHE_VERSION = 1
_SCAN_CACHE_NAME = "tdx_scan_cache.json"


def _scan_cache_path() -> Path:
    """指纹缓存落地路径（data_cache/tdx_scan_cache.json）。"""
    from config import DATA_DIR
    return Path(DATA_DIR) / _SCAN_CACHE_NAME


def _load_scan_cache(vipdoc_root: str | Path) -> dict | None:
    """读取指纹缓存。

    返回 {相对vipdoc根的路径: (mtime_ns, size)}；以下任一情况返回 None（调用方据此走全量重扫）：
      - 缓存文件不存在 / 不是合法 JSON / 顶层结构不符；
      - version 与当前版本不一致（缓存格式升级）；
      - 记录的 vipdoc_root 与本次不同（数据源路径变化）。
    合法条目必须是 [int, int]；个别坏条目丢弃，其余仍可用（不因一条坏数据整体失效）。
    """
    try:
        raw = json.loads(_scan_cache_path().read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(raw, dict) or raw.get("version") != _SCAN_CACHE_VERSION:
        return None
    try:
        if Path(str(raw.get("vipdoc_root", ""))) != Path(str(vipdoc_root)):
            return None
    except Exception:
        return None
    files = raw.get("files")
    if not isinstance(files, dict):
        return None
    out: dict[str, tuple[int, int]] = {}
    for sym, v in files.items():
        if (isinstance(v, list) and len(v) == 2
                and isinstance(v[0], int) and isinstance(v[1], int)):
            out[str(sym)] = (v[0], v[1])
    return out


def _save_scan_cache(vipdoc_root: str | Path, fingerprints: dict) -> None:
    """原子写入指纹缓存。

    - 先写同目录临时文件，再 os.replace 覆盖（Windows 上为原子替换），避免进程中断
      留下半截 JSON 导致下次误判；
    - 任何异常都吞掉：缓存只是加速手段，写失败绝不影响本次同步结果。
    """
    p = _scan_cache_path()
    payload = {
        "version": _SCAN_CACHE_VERSION,
        "vipdoc_root": str(vipdoc_root),
        "files": {str(s): [int(fp[0]), int(fp[1])] for s, fp in fingerprints.items()},
    }
    tmp = None
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=p.name + ".", suffix=".tmp", dir=str(p.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        os.replace(tmp, p)
        tmp = None
    except Exception:
        pass
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except Exception:
                pass


def import_vipdoc_to_db_incremental(vipdoc_root: str | Path,
                                     symbols: list[str] = None,
                                     n_days: int = 5,
                                     progress_callback=None) -> dict:
    """
    增量同步：每个 .day 文件只读取末尾 N 条记录，按单只股票各自最新日期过滤。

    比全量导入快 100 倍以上（每个文件只读 ~160 字节 vs 全部 37KB）。

    「无变化短路」（性能优化）：
        scan_vipdoc 已用一次 stat 拿到每个文件的 (mtime_ns, size)，二者构成指纹。
        将本次指纹与上次落盘指纹比对——
          * 指纹未变 **且** 库中已有该股票数据 → 直接跳过，不再读文件；
          * 指纹变化 / 新增文件 / 库中尚无该股票 → 正常读 tail（或全量）并入库。
        无缓存（首次）、缓存损坏、缓存版本不符、vipdoc 路径变化 → 全量读一次并重建缓存，
        与优化前行为完全一致（不引入「首次启动漏同步」的新语义）。

    语义保证（与优化前逐字段一致）：
        * 该入库的仍会入库；``imported``/``skipped``/``errors`` 含义不变；
        * 出错的文件不写指纹 → 下次自动重试；
        * 短路仅在「指纹一致 且 库中已有数据」时发生，故不会漏过任何新增 / 变更。

    注意：数据库中完全没有数据的股票会自动触发全量导入（而非仅读尾部），
    确保新加入的股票能获取完整历史。
    """
    from data.database import insert_kline, insert_kline_batch, get_all_latest_dates

    all_files = scan_vipdoc(vipdoc_root)
    if symbols:
        all_files = [f for f in all_files if f["symbol"] in symbols]
    # 只保留四大板块 A股（排除指数399xxx/债券/ETF/基金等）
    from .database import is_target_stock
    # 🔴 必须传 market：sh 目录 000xxx 是上证指数，与深市 000xxx 个股同形
    all_files = [f for f in all_files if is_target_stock(f["symbol"], f.get("market"))]
    if not all_files:
        return {"imported": 0, "stocks": [], "errors": ["未找到 .day 文件"]}

    # 一次查询获取所有股票的最新日期（替代 5000+ 次单股查询）
    stock_date_map = get_all_latest_dates()

    # 上次指纹快照（None=无有效缓存 → 本次全量读并重建）
    root_p = Path(vipdoc_root)
    prev_fp = _load_scan_cache(vipdoc_root)
    new_fp: dict[str, tuple[int, int]] = {}

    result = {"imported": 0, "stocks": [], "errors": [], "skipped": 0}
    total = len(all_files)

    # 先收集「有新数据」的文件，达到阈值再批量写；指纹/计数只在落盘成功后登记
    # （见 _book），与逐只 insert_kline 的语义逐字段一致：写失败的文件不写指纹 →
    # 下次自动重试。注意「无变化短路」判定逻辑完全不受影响（只读 prev_fp）。
    pending: list[dict] = []

    def _book(batch: list[dict]) -> None:
        """登记一批已成功落盘的文件：更新指纹快照 + imported(按只计) + stocks 明细。"""
        for rec in batch:
            new_fp[rec["key"]] = rec["fp"]
            result["imported"] += 1
            result["stocks"].append({
                "symbol": rec["symbol"], "market": rec["market"],
                "rows": rec["rows"],
                "start": rec["start"], "end": rec["end"],
            })

    def _flush() -> None:
        """批量落盘 pending。

        与逐只 insert_kline 等价：写入行数 / source / 主键覆盖语义一致；
        批量失败时回退逐只写，保留逐股错误粒度（出错文件不写指纹）。
        """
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
                    insert_kline(rec["symbol"], rec["df"], source="tdx")
                    _book([rec])
                except Exception as e2:
                    result["errors"].append(f"{rec['symbol']}: {e2}")

    for idx, finfo in enumerate(all_files):
        sym = finfo["symbol"]
        fp = (int(finfo.get("mtime_ns", -1)), int(finfo.get("size", -1)))
        # 缓存键用「相对 vipdoc 根的路径」而非 symbol：同一代码会同时在沪深两市各有一个
        # 文件（如 sh000001 与 sz000001），仅用 6 位 symbol 会键冲突，导致其中一份每次被重读。
        try:
            key = finfo["path"].relative_to(root_p).as_posix()
        except Exception:
            key = f"{finfo['market']}/{sym}.day"
        try:
            stock_latest = stock_date_map.get(sym)

            # ── 无变化短路：指纹一致 且 库中已有该股票 → 无需读文件 ──
            if (prev_fp is not None and stock_latest is not None
                    and prev_fp.get(key) == fp):
                new_fp[key] = fp
                result["skipped"] += 1
                if progress_callback:
                    progress_callback(idx + 1, total, sym)
                continue

            if stock_latest is None:
                # 数据库中完全没有该股票数据 → 全量导入
                df = parse_day_file(finfo["path"])
            else:
                # 已有数据 → 增量：只读尾部，过滤已存在的日期
                # 读取 2 倍 n_days 以覆盖更长的时间缺口
                df = parse_day_file_tail(finfo["path"], n_records=max(n_days, 10))
                if df is not None and not df.empty:
                    df = df[df.index > pd.Timestamp(stock_latest)]

            if df is None or df.empty:
                # 已读且确认无新数据 → 记录指纹，供下次短路
                new_fp[key] = fp
                result["skipped"] += 1
                if progress_callback:
                    progress_callback(idx + 1, total, sym)
                continue

            # 收集待写；指纹 / imported / stocks 在落盘成功后由 _book 登记
            pending.append({
                "key": key, "symbol": sym, "df": df, "source": "tdx",
                "fp": fp, "market": finfo["market"], "rows": len(df),
                "start": str(df.index.min().date()),
                "end": str(df.index.max().date()),
            })
            if len(pending) >= _WRITE_BATCH_SIZE:
                _flush()
        except Exception as e:
            # 出错不记录指纹 → 下次自动重试该文件
            result["errors"].append(f"{sym}: {e}")

        if progress_callback:
            progress_callback(idx + 1, total, sym)

    # 先把待写批量落盘（登记 new_fp），再原子落盘指纹缓存
    _flush()
    # 原子落盘：new_fp 只含「已成功处理或确认未变」的文件（消失的文件自然被剔除）
    _save_scan_cache(vipdoc_root, new_fp)
    return result


def import_vipdoc_to_db_direct(vipdoc_root: str | Path,
                               symbols: list[str] = None,
                               progress_callback=None) -> dict:
    """
    🔴🔴 危险：本函数直接写入**原始价（不复权）**，会**静默报废整库前复权数据**！🔴🔴

    自 2026-09-19 起，`daily_kline` 物化存储的是**前复权价**（由 `adjust_factor` +
    `xdxr_event` 计算）。本函数调用 `insert_kline(sym, df, source="tdx")` 写入的却是
    `.day` 解析出的**原始价**，一旦执行，整库所有股票的 K 线都会被替换成未复权价，
    且**不报错、不提示**，用户往往很久以后才察觉数据全错。

    绝不要用本函数做「全量导入/数据修复」。正确做法是走固定顺序的三步重建链：

        ① tools/rebuild_kline_from_tdx.py   重灌原始价
        ② tools/build_adj_factor.py         重算后复权因子
        ③ tools/materialize_qfq.py --force  物化为前复权价

    或直接调用封装好的 `data.qfq_pipeline.run_pipeline()`（UI 按钮即走此路径）。

    仅保留本函数用于：逐符号调试、单只股票原始价对照等**明确知道自己在做什么**的场景。
    """
    from data.database import insert_kline, insert_kline_batch, is_target_stock

    all_files = scan_vipdoc(vipdoc_root)

    if symbols:
        all_files = [f for f in all_files if f["symbol"] in symbols]

    # 🔴 按「市场 + 前缀」过滤，丢弃 sh 目录的 000xxx 上证指数等
    all_files = [f for f in all_files if is_target_stock(f["symbol"], f.get("market"))]

    if not all_files:
        return {"imported": 0, "stocks": [], "errors": ["未找到 .day 文件"]}

    result = {"imported": 0, "stocks": [], "errors": []}
    total = len(all_files)

    # 先解析收集 → 达到阈值批量写（复用 insert_kline_batch）
    pending: list[dict] = []

    def _book(batch: list[dict]) -> None:
        for rec in batch:
            result["imported"] += rec["rows"]
            result["stocks"].append({
                "symbol": rec["symbol"],
                "market": rec["market"],
                "rows": rec["rows"],
                "start": rec["start"],
                "end": rec["end"],
            })

    def _flush() -> None:
        """批量落盘 pending；批量失败时回退逐只写以保留逐股错误粒度。"""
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
                    insert_kline(rec["symbol"], rec["df"], source="tdx")
                    _book([rec])
                except Exception as e2:
                    result["errors"].append(f"{rec['symbol']}: {e2}")

    for idx, finfo in enumerate(all_files):
        sym = finfo["symbol"]
        try:
            df = parse_day_file(finfo["path"])
            if df is None:
                result["errors"].append(f"{sym}: 文件为空或格式异常")
                continue

            pending.append({
                "symbol": sym,
                "df": df,
                "source": "tdx",
                "market": finfo["market"],
                "rows": len(df),
                "start": str(df.index.min().date()),
                "end": str(df.index.max().date()),
            })
            if len(pending) >= _WRITE_BATCH_SIZE:
                _flush()

        except Exception as e:
            result["errors"].append(f"{sym}: {e}")

        if progress_callback:
            progress_callback(idx + 1, total, sym)

    _flush()
    return result


# ────────────────────────── CLI ──────────────────────────

def _main():
    """命令行入口: python -m data.tdx_reader <vipdoc路径>"""
    import argparse

    parser = argparse.ArgumentParser(description="通达信 .day → DuckDB 导入工具")
    parser.add_argument("vipdoc", type=str, nargs="?", default=None,
                        help="vipdoc 目录路径（默认扫描 C:/zd_zxzq_gm/vipdoc）")
    parser.add_argument("--dry-run", action="store_true", help="仅预览不写入")
    parser.add_argument("-s", "--symbol", type=str, nargs="*", help="指定股票代码")
    args = parser.parse_args()

    # 默认路径
    if args.vipdoc is None:
        from config import get_tdx_vipdoc_path
        detected = get_tdx_vipdoc_path()
        if detected:
            args.vipdoc = detected
        else:
            print("未找到通达信 vipdoc 目录，请手动指定路径")
            return

    vipdoc = Path(args.vipdoc)

    print("=" * 60)
    print(f"  通达信 .day → DuckDB 导入")
    print(f"  路径: {vipdoc}")
    print("=" * 60)

    # 扫描
    files = scan_vipdoc(vipdoc)
    if args.symbol:
        files = [f for f in files if f["symbol"] in args.symbol]

    if not files:
        print("\n未找到 .day 文件。请在券商客户端中浏览日K线图以下载数据。")
        return

    total_rows = sum(f["estimated_rows"] for f in files)
    print(f"\n扫描到 {len(files)} 个 .day 文件, 预估 {total_rows:,} 行数据:")
    for f in files[:20]:
        print(f"  {f['market']}{f['symbol']}.day  "
              f"({f['size']/1024:.1f} KB, ~{f['estimated_rows']} 行)")
    if len(files) > 20:
        print(f"  ... 及其他 {len(files) - 20} 个文件")

    if args.dry_run:
        print(f"\n[预览模式] 未写入数据库")
        return

    # 导入
    print("\n导入中...")
    result = import_vipdoc_to_db_direct(vipdoc, args.symbol,
                                         progress_callback=lambda c, t, s: print(
                                             f"  [{c}/{t}] {s}"))
    print(f"\n完成: {result['imported']} 行 ({len(result['stocks'])} 只股票)")

    if result["errors"]:
        print(f"\n错误 ({len(result['errors'])}):")
        for e in result["errors"][:10]:
            print(f"  {e}")

    # 显示 DB 状态
    from data.database import get_stocks_in_db
    existing = get_stocks_in_db()
    if not existing.empty:
        print(f"\n数据库状态: {len(existing)} 只股票, {existing['rows'].sum()} 行")


if __name__ == "__main__":
    _main()
