"""
通用工具函数：金额格式化、交易时段检测、API 重试
"""
import time
import functools
from datetime import datetime, time as dt_time
import pandas as pd


# ════════════════ 交易时段检测 ════════════════

# A股交易时段: 周一至周五 9:30-11:30, 13:00-15:00
_MORNING_START = dt_time(9, 30)
_MORNING_END = dt_time(11, 30)
_AFTERNOON_START = dt_time(13, 0)
_AFTERNOON_END = dt_time(15, 0)


def is_trading_time() -> bool:
    """判断当前是否处于 A 股连续竞价时段（周一至周五 9:30-15:00）"""
    now = datetime.now()
    if now.weekday() >= 5:  # 周六日
        return False
    t = now.time()
    return (_MORNING_START <= t <= _MORNING_END) or (_AFTERNOON_START <= t <= _AFTERNOON_END)


def get_cache_ttl(short_minutes: int = 5, long_minutes: int = 30) -> int:
    """根据是否交易时段返回合适的缓存 TTL（分钟）"""
    return short_minutes if is_trading_time() else long_minutes


def latest_trading_day() -> datetime:
    """返回最近的交易日（周一至周五，排除周六日）"""
    from datetime import timedelta
    d = datetime.now()
    while d.weekday() >= 5:  # 周六=5, 周日=6
        d -= timedelta(days=1)
    return d


def is_weekend(dt: datetime | None = None) -> bool:
    """判断是否为周六或周日"""
    if dt is None:
        dt = datetime.now()
    return dt.weekday() >= 5


# ════════════════ API 重试 ════════════════

def retry(times: int = 2, delay: float = 1.0):
    """装饰器：函数失败后自动重试（仅捕获 Exception）"""
    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            last_exc = None
            for attempt in range(times + 1):
                try:
                    return func(*args, **kwargs)
                except Exception as e:
                    last_exc = e
                    if attempt < times:
                        time.sleep(delay)
            raise last_exc
        return wrapper
    return decorator


def retry_call(func, *args, times: int = 2, delay: float = 1.0, **kwargs):
    """调用 func，失败时自动重试。所有重试失败返回 None。"""
    for attempt in range(times + 1):
        try:
            return func(*args, **kwargs)
        except Exception:
            if attempt == times:
                return None
            time.sleep(delay)
    return None


# ════════════════ 加固 HTTP 请求 ════════════════

import random
import requests as _requests

_USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36 Edg/125.0.0.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:128.0) Gecko/20100101 Firefox/128.0",
]


def _random_ua() -> str:
    return random.choice(_USER_AGENTS)


def resilient_session() -> _requests.Session:
    """创建带 UA 轮换和基础请求头的 Session"""
    s = _requests.Session()
    s.headers.update({
        "User-Agent": _random_ua(),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Accept-Encoding": "gzip, deflate, br",
        "Cache-Control": "no-cache",
    })
    return s


def resilient_get(url: str, params: dict = None, timeout: int = 30,
                  max_retries: int = 3, base_delay: float = 1.0,
                  session: _requests.Session | None = None,
                  **kwargs) -> _requests.Response:
    """
    带指数退避和 UA 轮换的 GET 请求。

    Args:
        max_retries: 最大重试次数（不含首次）
        base_delay: 基础退避延迟（秒），每次重试翻倍
        session: 可选，共用 Session 以复用连接
    """
    s = session or resilient_session()
    for attempt in range(max_retries + 1):
        try:
            if attempt > 0:
                s.headers["User-Agent"] = _random_ua()
            return s.get(url, params=params, timeout=timeout, **kwargs)
        except Exception:
            if attempt == max_retries:
                raise
            time.sleep(base_delay * (2 ** attempt) + random.uniform(0, 0.5))


# ════════════════ 金额格式化 ════════════════

def parse_cn_money(val: str) -> float:
    """解析带中文单位的金额字符串，如 '18.47亿' → 1847000000, '1.27万' → 12700"""
    if isinstance(val, (int, float)):
        return float(val)
    val = str(val).strip()
    if not val:
        return 0.0
    num_str = val.rstrip("亿万千百")
    unit = val[len(num_str):]
    try:
        num = float(num_str)
    except ValueError:
        return 0.0
    if "亿" in unit:
        num *= 100_000_000
    elif "万" in unit:
        num *= 10_000
    return num


def fmt_yuan(val: float, signed: bool = False) -> str:
    """格式化「元」金额，自动选择亿/万/元单位"""
    if pd.isna(val) or val == 0:
        return "0"
    prefix = ""
    if signed:
        prefix = "+" if val > 0 else "-"
    v = abs(val)
    if v >= 1e8:
        return f"{prefix}{v / 1e8:.2f}亿"
    elif v >= 1e4:
        return f"{prefix}{v / 1e4:.2f}万"
    return f"{prefix}{v:.0f}"


def fmt_wan(val: float, signed: bool = False) -> str:
    """格式化「万元」金额，输出统一用亿"""
    if pd.isna(val) or val == 0:
        return "0"
    prefix = ""
    if signed:
        prefix = "+" if val > 0 else "-"
    v = abs(val)
    if v >= 1e4:
        return f"{prefix}{v / 1e4:.2f}亿"
    return f"{prefix}{v / 1e4:.4f}亿"


# ════════════════ 指标卡片 ════════════════

import streamlit as st


def display_kpi_row(items: list[tuple[str, str | int | float, str | None]],
                    *, delta_color: str = "inverse") -> None:
    """
    渲染一行等宽 KPI 指标卡片。

    参数:
        items: [(label, value, delta), ...] 每项一个三元组，delta 可为 None
        delta_color: 透传给 st.metric 的配色。默认 "inverse" 即 CN 红涨绿跌
            （Streamlit 默认 "normal" 是美股配色：正=绿，与本项目约定相反）。
            ⚠️ delta 若非带正负号的数值（如恒正占比 "85%"、文本状态 "超卖"），
            必须显式传 "off"，否则 Streamlit 只看首字符判正负 → 颜色恒定。
    """
    if not items:
        return
    cols = st.columns(len(items))
    for i, (label, val, delta) in enumerate(items):
        with cols[i]:
            st.metric(label, val, delta=delta, delta_color=delta_color)


# ════════════════ 数据展示辅助 ════════════════

def search_stocks(df: pd.DataFrame, kw: str) -> pd.DataFrame:
    """在 DataFrame 中按 code/name 模糊搜索，返回匹配行"""
    if not kw:
        return df
    kw_lower = kw.lower()
    mask = (df["code"].astype(str).str.contains(kw_lower) |
            df["name"].astype(str).str.lower().str.contains(kw_lower))
    return df[mask]


# ════════════════ 列重命名守卫 ════════════════
#
# 🔴 为什么需要这两个函数
#    pandas 的 ``df.rename(columns={...})`` 对**不存在的键静默跳过**。于是「上游改了列名」
#    不会报错，只会静默退化成：
#      (a) 表格少一列（异常被掩盖，如 tab9_lhb 曾把「代码」列整列丢掉）；
#      (b) 丢单位标注（如 ``"成交净买额"`` 漂移成 ``"成交净买额(亿)"`` → 1e8 元被读成 1e8 亿）。
#    (b) 比 (a) 更隐蔽 —— 列还在、数字还在，只有单位悄悄没了。
#    下面两个函数把这种**隐性契约显式化**：默认全部键必需，缺失即报错；
#    确属「按设计可能不存在」的键，必须写进 ``optional=`` 显式声明（而不是靠静默跳过）。
#
#    守卫：``tests/test_no_silent_rename.py``（静态：tabs/ 与 ui/ 禁止裸 rename）
#         ``tests/test_rename_strict.py``（动态：两函数的缺键语义 + 承重验证）


def rename_strict(df: pd.DataFrame, mapping: dict, *, where: str = "",
                  optional=()) -> pd.DataFrame:
    """按 ``mapping`` 重命名列，并**校验必需键确实存在**；缺失即 ``KeyError``。

    参数:
        df:      待处理的 DataFrame（不会被修改）。
        mapping: ``{旧列名: 新列名}``。
        where:   出错时用于定位的调用点标识（建议写 ``"tabs/xxx.py:<行号>"``）。
        optional: ``mapping`` 中**允许缺失**的键集合。这些键缺失时静默跳过；
                  **未列入 optional 的键缺失一律报错**。

    返回: 重命名后的**新** DataFrame。

    异常: ``KeyError`` —— 必需键缺失，消息含 ``where`` 与实际列名。

    用法::

        display = rename_strict(display, {
            "code": "代码", "name": "名称",
        }, where="tabs/tab9_lhb.py:90")
    """
    opt = set(optional)
    missing = [k for k in mapping if k not in df.columns]
    hard_missing = [k for k in missing if k not in opt]
    if hard_missing:
        raise KeyError(
            f"{where or 'rename_strict'}: 待重命名的列不存在 {sorted(hard_missing)}；"
            f"实际列 = {list(df.columns)}。"
            f"（若该列确为可选，请显式写进 optional=；不要靠 rename 静默丢列）"
        )
    return df.rename(columns={k: v for k, v in mapping.items() if k in df.columns})


def rename_tolerant(df: pd.DataFrame, mapping: dict, *, where: str = ""):
    """尽力重命名：只重命名存在的键，并**返回实际缺失的键**（不抛异常）。

    返回: ``(df2, missing)`` —— ``missing`` 是 ``mapping`` 中不存在的键列表。

    用于「键按设计可能不存在、且希望把缺失**暴露给用户**」的场景。调用方可把 ``missing``
    渲染成 ``st.caption``，让「这页少了哪几列」看得见（禁止无声无息）。
    """
    missing = [k for k in mapping if k not in df.columns]
    if missing:
        print(f"[utils][WARN] {where or 'rename_tolerant'}: 列不存在，已跳过重命名 {missing}")
    out = df.rename(columns={k: v for k, v in mapping.items() if k in df.columns})
    return out, missing


# 通用的列名映射：英文 → 中文
_STOCK_COLUMN_MAP = {
    "code": "代码", "name": "名称", "price": "最新价",
    "pct_change": "涨跌幅(%)", "volume": "成交量(手)", "turnover": "成交额(元)",
    "pe": "市盈率", "pb": "市净率",
    "market_cap": "总市值", "circulating_cap": "流通市值",
    "turnover_rate": "换手率(%)", "industry": "行业",
}


def format_stock_display(df: pd.DataFrame,
                         money_cols: list[str] = None,
                         pct_cols: list[str] = None,
                         extra_rename: dict = None,
                         drop_after: list[str] = None) -> pd.DataFrame:
    """
    统一格式化股票展示 DataFrame：
    - price/pct_change 保留2位
    - 可选金额列格式化（fmt_yuan）
    - 列名中文化
    - 自动补充 _STOCK_COLUMN_MAP 中存在的列

    返回新的展示用 DataFrame（不修改原 df）。
    """
    display = df.copy()

    # 数值统一：所有 float 列保留两位小数（金额/百分比列在下方已转字符串，不受影响）
    for _col in display.columns:
        if pd.api.types.is_float_dtype(display[_col]):
            display[_col] = display[_col].round(2)

    # money formatting
    if money_cols:
        for mc in money_cols:
            if mc in display.columns:
                display[mc] = display[mc].apply(lambda x: fmt_yuan(x, signed=True))

    # pct formatting
    if pct_cols:
        for pc in pct_cols:
            if pc in display.columns:
                display[pc] = display[pc].apply(lambda x: f"{x:+.1f}%" if x != 0 else "0%")

    # rename
    rename_dict = {k: v for k, v in _STOCK_COLUMN_MAP.items() if k in display.columns}
    if extra_rename:
        rename_dict.update({k: v for k, v in extra_rename.items() if k in display.columns})
    display = display.rename(columns=rename_dict)

    # 列排序：标准列（代码/名称/最新价/涨跌幅...）按 _STOCK_COLUMN_MAP 顺序排前面
    # 其余列保持原顺序跟在后面
    std_cols = [v for k, v in _STOCK_COLUMN_MAP.items() if v in display.columns]
    other_cols = [c for c in display.columns if c not in std_cols]
    display = display[std_cols + other_cols]

    # drop
    if drop_after:
        display = display[[c for c in display.columns if c not in drop_after]]

    return display


def round_df(df: pd.DataFrame, decimals: int = 2) -> pd.DataFrame:
    """复制 DataFrame，将所有 float 列四舍五入到指定小数位（字符串/整数/日期列不变）。

    用于 st.dataframe 展示前统一数值精度，不修改原 df。
    """
    out = df.copy()
    for c in out.columns:
        if pd.api.types.is_float_dtype(out[c]):
            out[c] = out[c].round(decimals)
    return out


def sign_color(v) -> str:
    """按国内习惯返回涨跌色 token：正 → UP(#E4393F) / 负 → DOWN(#2E9E44) / 零或非数 → ""。

    全站「红涨绿跌」的单一事实来源：style_pct_col 与 render_table(color_sign=True)
    均引用本函数，保证「正=红、负=绿」不会被任何一处写反（由
    tests/test_ui_table_landing.py 直接断言色值，防回退）。
    """
    from ui.theme import UP, DOWN
    try:
        fv = float(v)
    except (TypeError, ValueError):
        return ""
    if fv > 0:
        return UP
    if fv < 0:
        return DOWN
    return ""


def style_pct_col(style, col: str):
    """给数值列加红涨绿跌着色（中国习惯：红涨绿跌），返回 Styler 供 st.dataframe 使用。

    用法:
        st.dataframe(style_pct_col(df.style, "涨跌幅(%)"), column_config={...})
    注意：着色列会牺牲该列的可排序性。色值一律取自 ui.theme token（经 sign_color）。
    """
    if col not in style.data.columns:
        return style

    def fn(v):
        c = sign_color(v)
        return f"color:{c};font-weight:600" if c else ""

    # pandas >= 2.1 用 Styler.map，旧版本用 Styler.applymap
    m = getattr(style, "map", None) or getattr(style, "applymap", None)
    if m is None:
        return style
    return m(fn, subset=[col])


def render_table(df: pd.DataFrame, *, pct_cols=(), money_cols=(), num_cols=(),
                 percent_cols=(), progress_cols=(), progress_format="%.0f",
                 width="stretch", hide_index=True, color_sign=False) -> None:
    """统一表格渲染：金额/百分比列用 NumberColumn 格式化（保留可排序）。

    参数:
        pct_cols:      带符号百分比列（显示为 +x.xx%），用于涨跌幅；
                       color_sign=True 时给第一个加红涨绿跌着色（该列不可排序）。
        money_cols:    金额列名（保留数值，显示为 2 位），单位请写进列名如「主力净额(亿)」
        num_cols:      其余保留 2 位小数的数值列
        percent_cols:  无符号百分比列（显示为 x.xx%），用于换手率/占比等「非涨跌」比率
        progress_cols: 进度条列（ProgressColumn，0~100），用于评分 / 综合分等分值列
        progress_format: 进度条列的数值格式（默认 ``%.0f``；需要小数精度时传 ``%.1f``）
        color_sign:    True 时给第一个 pct_col 加红涨绿跌着色（该列不可排序）

    说明：金额保留数值而非转成"1.23亿"字符串，以便排序；对比体验参见 round_df。
    新增 percent_cols / progress_cols / progress_format 均为可选关键字参数，
    旧调用点行为不变（向后兼容）。
    """
    cfg = {}
    for c in pct_cols:
        if c in df.columns:
            cfg[c] = st.column_config.NumberColumn(format="%+.2f%%")
    for c in percent_cols:
        if c not in cfg and c in df.columns:
            cfg[c] = st.column_config.NumberColumn(format="%.2f%%")
    for c in money_cols:
        if c in df.columns:
            cfg[c] = st.column_config.NumberColumn(format="%.2f")
    for c in num_cols:
        if c not in cfg and c in df.columns:
            cfg[c] = st.column_config.NumberColumn(format="%.2f")
    for c in progress_cols:
        if c in df.columns:
            cfg[c] = st.column_config.ProgressColumn(
                format=progress_format, min_value=0, max_value=100)
    for c in ("代码", "名称", "code", "name", "symbol"):
        if c in df.columns:
            cfg[c] = st.column_config.TextColumn(width="small")

    styled = df.style
    if color_sign and pct_cols:
        styled = style_pct_col(df.style, pct_cols[0])
    st.dataframe(styled, width=width, hide_index=hide_index, column_config=cfg)
