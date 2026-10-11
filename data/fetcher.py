"""
数据获取统一接口：AKShare (A股) 和 yfinance (美股/港股)
仅使用真实数据源，不生成模拟数据

缓存优先级: DuckDB 数据库 > CSV 文件 > 网络请求
获取数据后同时写入 DuckDB 和 CSV（双写）
"""
import pandas as pd
from .store import load_from_csv, save_to_csv
from .database import get_kline, insert_kline
# 🔴 复用 data/sync.py 的「上游列契约」（值含 amount），保证两个取数入口列口径一致：
#    旧版此处硬编码 5 列，与 sync.py 旧版同型 —— 把 akshare 返回的 amount（成交额/元）
#    整列丢掉，再经 database.insert_kline*「无 amount 列写 None」兜底 → 静默 NULL。
#    data.sync 顶层只 import pandas/time/datetime，不 import 本模块，无循环导入。
from .sync import _KLINE_SOURCE_COLS


def _symbol_to_sina(symbol: str) -> str:
    """将 6 位代码转为新浪格式 sh600036 / sz000001"""
    if symbol.startswith(("6", "5", "9")):
        return f"sh{symbol}"
    elif symbol.startswith(("0", "3", "2")):
        return f"sz{symbol}"
    return symbol


def _fetch_akshare_sina(symbol: str, start: str, end: str) -> pd.DataFrame:
    """通过 AKShare 的 stock_zh_a_daily (新浪源) 获取 A 股日线"""
    import akshare as ak
    raw = ak.stock_zh_a_daily(
        symbol=_symbol_to_sina(symbol),
        start_date=start, end_date=end, adjust="qfq"
    )
    df = raw.copy()
    df["date"] = pd.to_datetime(df["date"])
    df = df.set_index("date")
    # 🔴 按契约取交集保留 amount（旧版硬编码 5 列会丢掉成交额，与 sync.py 同型缺陷）。
    #    outstanding_share/turnover 不在 daily_kline 表结构内，按契约排除。
    df = df[[c for c in _KLINE_SOURCE_COLS if c in df.columns]]
    df = df.sort_index()
    return df


def _fetch_akshare(symbol: str, start: str, end: str) -> pd.DataFrame:
    """A 股数据获取：新浪源（东方财富 push2 已被封禁，不再回退）"""
    return _fetch_akshare_sina(symbol, start, end)


def _fetch_yfinance(symbol: str, start: str, end: str) -> pd.DataFrame:
    """通过 yfinance 获取美股/港股日线"""
    try:
        import yfinance as yf
        ticker = yf.Ticker(symbol)
        df = ticker.history(start=start, end=end)
        if df.empty:
            raise ValueError("yfinance 返回空数据")
    except Exception as e:
        # 某些环境下 yfinance 可能受限，尝试调整
        raise RuntimeError(f"yfinance 获取 {symbol} 失败: {e}")

    df = df.rename(columns={
        "Open": "open", "High": "high", "Low": "low",
        "Close": "close", "Volume": "volume",
    })
    df = df[["open", "high", "low", "close", "volume"]]
    return df


def fetch_benchmark(symbol: str, start: str, end: str, use_cache: bool = True) -> pd.DataFrame:
    """
    获取基准指数日线数据（沪深300 / 中证500）— DB优先，API补充（双写）。

    返回形状：index 为 date（升序），含 close 列，供 compute_benchmark_metrics 使用。

    取数链路：
      1) 库优先：get_index_kline(resolve_index_symbol(symbol))
      2) 库空则联网：ak.stock_zh_index_daily(symbol=<市场限定形式>)，取到后双写 index_daily
      3) 仍失败 → RuntimeError（含尝试过的 symbol 与根因，不丢）
    """
    from data.database import get_index_kline, resolve_index_symbol, insert_index_kline

    # 先解析成市场限定形式（'000300'/'sh000300'/'沪深300' 都归一到 sh000300）。
    # ⚠️ 不走 _symbol_to_sina：那会把 0 开头的指数误写成 sz000300，取错标的。
    market_sym = resolve_index_symbol(symbol)

    # 1) DB 优先
    if use_cache:
        db_data = get_index_kline(market_sym, start, end)
        if not db_data.empty:
            return db_data[["close"]].copy().sort_index()

    # 2) API（新浪指数日线接口服务指数，AKShare 的 stock_zh_index_daily）
    import akshare as ak
    try:
        raw = ak.stock_zh_index_daily(symbol=market_sym)
    except Exception as e:
        raise RuntimeError(
            f"获取基准指数失败: 输入={symbol!r} 已解析为 {market_sym!r} —— 根因: {e}"
        ) from e

    if raw is None or raw.empty:
        raise RuntimeError(
            f"获取基准指数失败: 输入={symbol!r} 已解析为 {market_sym!r} —— "
            f"接口返回空（可能代码不存在或网络异常）"
        )

    df = raw.copy()
    df["date"] = pd.to_datetime(df["date"])
    df = df.set_index("date")
    df = df[["open", "high", "low", "close", "volume"]].sort_index()

    # 2.5) 双写回库，下次直接走 DB 优先
    try:
        insert_index_kline(market_sym, df, source="akshare_index")
    except Exception:
        pass  # 回写失败不阻断本次返回

    # 3) 按请求区间裁剪（接口返回全历史）
    if start:
        df = df[df.index >= pd.Timestamp(start)]
    if end:
        df = df[df.index <= pd.Timestamp(end)]
    return df[["close"]].copy()



def _detect_source(symbol: str) -> str:
    if symbol.isdigit() and len(symbol) == 6:
        return "akshare"
    return "yfinance"


def fetch_data(symbol: str, start: str, end: str, source: str | None = None,
               use_cache: bool = True) -> pd.DataFrame:
    """
    获取股票历史日线数据。缓存优先级: DuckDB > CSV > 网络。
    从网络获取后会同时写入 DuckDB 和 CSV（双写）。

    参数:
        symbol: 股票代码 (A股如 "600036", 美股如 "AAPL")
        start: 起始日期 "YYYY-MM-DD"
        end: 结束日期 "YYYY-MM-DD"
        source: 数据源 "akshare"/"yfinance"，为 None 时自动推断
        use_cache: 是否使用本地缓存
    """
    if source is None:
        source = _detect_source(symbol)

    if use_cache:
        # 1) 优先从 DuckDB 读取
        db_data = get_kline(symbol, start, end)
        if not db_data.empty:
            return db_data

        # 2) 回退到 CSV
        cached = load_from_csv(symbol)
        if cached is not None:
            # 把 CSV 数据回写到 DB，方便后续查询
            try:
                insert_kline(symbol, cached, source=source)
            except Exception:
                pass  # DB 写入失败不影响主流程
            return cached.loc[start:end]

    # 3) 从网络获取
    fetcher = _fetch_akshare if source == "akshare" else _fetch_yfinance
    df = fetcher(symbol, start, end)

    if use_cache:
        # 双写: CSV + DuckDB
        save_to_csv(symbol, df)
        try:
            insert_kline(symbol, df, source=source)
        except Exception:
            pass  # DB 写入失败不影响主流程
    return df
