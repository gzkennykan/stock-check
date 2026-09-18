"""
A 股涨跌停规则：按板块 + ST 分档 + 成交日期计算涨跌停幅度

板块规则（注册制全面落地后）:
  主板(60/00)      ±10%
  创业板(300/301)  ±20%
  科创板(688/689)  ±20%
  北交所(8/4)      ±30%

ST 股分档（按成交日期）:
  主板 ST/*ST 在 2026-07-06 之前为 ±5%，当日及之后放宽至 ±10%（与普通股一致）；
  创业板/科创板/北交所 ST 历来与板块一致（20% / 30%），不做降档。
  来源：沪深北三所《交易规则》修订，央视网/证券时报/中国经济网 2026-07 报道。
"""
from datetime import date, datetime

from config import ST_LIMIT_REGIME_DATE, ST_LIMIT_PCT_BEFORE, ST_LIMIT_PCT_AFTER

_REGIME_DATE = datetime.fromisoformat(ST_LIMIT_REGIME_DATE).date()


def _normalize_date(trade_date):
    """将 trade_date 归一为 datetime.date；接受 str(ISO)/date/datetime/pandas.Timestamp。

    不抛异常：类型不同时尽量解析，实在无法解析退回 None（按规则生效后处理）。
    """
    if trade_date is None:
        return None
    if isinstance(trade_date, datetime):
        return trade_date.date()
    if isinstance(trade_date, date):
        return trade_date
    # pandas.Timestamp / numpy.datetime64 等带 .date() 的对象
    if hasattr(trade_date, "date") and callable(getattr(trade_date, "date", None)):
        try:
            return trade_date.date()
        except Exception:
            pass
    # 其余（如 ISO 字符串）尝试按日期解析
    try:
        return datetime.fromisoformat(str(trade_date)).date()
    except Exception:
        return None


def limit_pct(symbol: str = "", name: str = "", trade_date=None) -> float:
    """
    返回单日涨跌停幅度（小数，如 0.10 表示 ±10%）。

    symbol:    股票代码（用于板块判断）
    name:      股票名称（用于 ST 分档识别；含 "ST" 即覆盖 *ST）
    trade_date: 成交日期，用于按制度切换主板 ST 幅度。
                为 None 时按「规则生效后」处理（主板 ST 返回 0.10 = ST_LIMIT_PCT_AFTER）。

    ⚠️ 局限（务必知悉，非精确）：ST 判定依赖【当前】股票名称，无法还原历史改名。
        某股两年前可能还不叫 ST，本函数只能"尽力而为"地用当前名称近似，
        在涉及历史 ST 时期时可能给出与真实当时规则不符的幅度，绝不能宣称精确。
    """
    s = str(symbol).strip().zfill(6)

    # 板块基准幅度
    if s.startswith(("300", "301", "688", "689")):
        board_pct, is_main = 0.20, False
    elif s.startswith(("8", "4")):
        board_pct, is_main = 0.30, False
    else:
        board_pct, is_main = 0.10, True  # 主板: 6/0 开头

    # 主板 ST/*ST：制度切换前（早于 2026-07-06）为 ±5%，当日及之后 ±10%
    if is_main and name and "ST" in str(name):
        d = _normalize_date(trade_date)
        if d is not None and d < _REGIME_DATE:
            return ST_LIMIT_PCT_BEFORE      # 规则生效前：±5%
        return ST_LIMIT_PCT_AFTER           # 规则生效后 / 未传日期：±10%
    return board_pct


def limit_up_price(prev_close: float, symbol: str = "", name: str = "", trade_date=None) -> float:
    """涨停价 = 昨收 × (1 + 幅度)，四舍五入到分。"""
    return round(prev_close * (1 + limit_pct(symbol, name, trade_date)), 2)


def limit_down_price(prev_close: float, symbol: str = "", name: str = "", trade_date=None) -> float:
    """跌停价 = 昨收 × (1 - 幅度)，四舍五入到分。"""
    return round(prev_close * (1 - limit_pct(symbol, name, trade_date)), 2)
