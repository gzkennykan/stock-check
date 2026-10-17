"""
行业板块数据模块：行业分类、行业指数、板块热度分析、资金流向
"""
import logging
import pandas as pd
from pathlib import Path
from utils import retry

logger = logging.getLogger(__name__)

_CACHE_DIR = Path(__file__).parent.parent / "data_cache"

# 同花顺「即时」模式上游列名 → 业务列名。
# 依据 akshare 1.18.64 stock_feature/stock_fund_flow.py:315-334：symbol="即时" 时
# big_df 被显式赋 11 列名（序号|行业|行业指数|行业-涨跌幅|流入资金|流出资金|净额|
# 公司家数|领涨股|领涨股-涨跌幅|当前价）。
# ⚠️ 仅支持「即时」模式；3日/5日/10日/20日排行列名完全不同（含「阶段涨跌幅」，见同文件 :336-345），本函数不使用。
_ROTATION_SRC_MAP = {
    "行业":         "行业",
    "行业-涨跌幅":   "涨跌幅(%)",
    "流入资金":      "流入资金(亿)",
    "流出资金":      "流出资金(亿)",
    "净额":         "净额(亿)",
    "领涨股":       "领涨股",
    "领涨股-涨跌幅": "领涨股涨幅(%)",
}


def fetch_industry_list() -> list[str]:
    """获取所有行业板块名称列表（同花顺分类）— DB优先，API补充"""
    from data.database import get_industry_stocks_db
    try:
        industries = get_industry_stocks_db()
        if not industries.empty:
            names = industries["industry_name"].tolist()
            if names:
                return sorted(names)
    except Exception as e:
        logger.warning("读取行业成分股缓存失败，回退 API: %s", e)
    # DB 无数据：从 API 获取
    import akshare as ak
    try:
        df = ak.stock_board_industry_name_ths()
        if "name" in df.columns:
            return sorted(df["name"].tolist())
        elif "板块名称" in df.columns:
            return sorted(df["板块名称"].tolist())
        # 🔴 依据 akshare 1.18.64 stock_feature/stock_board_industry_ths.py：
        #    stock_board_industry_name_ths 显式 temp_df.columns = ["name", "code"]，
        #    真实列名就是 "name"。两级按列名均未命中 ⇒ 上游改版，必须响亮失败。
        #    （M15-B 删除原 iloc[:, 0] 第三级位置兜底：当前版本位置 0 恰好也是
        #    name，但位置口径不可依赖——上游前置插列即静默错位。教训同 data/zt_pool.py：
        #    顺序漂移无所谓，缺列必须炸。）
        raise ValueError(f"行业列表上游列缺失 [name]；实得列 {list(df.columns)}")
    except Exception as e:
        raise RuntimeError(f"获取行业列表失败: {e}")


@retry(times=2, delay=1.0)
def fetch_industry_index(industry_name: str, end_date: str = "") -> pd.DataFrame:
    """
    获取单个行业板块指数历史数据（同花顺 10jqka）。

    参数:
        industry_name: 行业名称，如 "半导体及元件"
        end_date: 结束日期 YYYYMMDD，默认当天

    🔴 取数/处理分离（M16，铁律 ㉙ 同族第四例）：``try`` 只包 akshare 调用
    （网络/上游可用性）并转 ``RuntimeError``；列解析与后处理**不吞异常** ——
    上游改版（缺日期列 / 缺收盘列）必须响亮失败。旧实现 ``except Exception:
    return pd.DataFrame()`` 把「取数失败」与「没数据」混为一谈，且缺 close 列时
    静默返回残局，是 M14/M15 连修三处同族后的最后一处。

    akshare 1.18.64 ``stock_board_industry_index_ths`` 实证列名（本机
    site-packages）：11 列分支显式 ``[日期, 开盘价, 最高价, 最低价, 收盘价,
    成交量, 成交额, _, _, _, _]`` ⇒ 真实路径是**中文列名**（``date`` 分支为
    防御码，当前版本不触发）；``收盘价`` 由下方循环改名为 ``close``。
    """
    import akshare as ak
    from datetime import datetime
    if not end_date:
        end_date = datetime.now().strftime("%Y%m%d")
    try:
        df = ak.stock_board_industry_index_ths(
            symbol=industry_name,
            end_date=end_date,
        )
    except Exception as e:
        raise RuntimeError(
            f"获取行业指数失败 {industry_name}@{end_date}: {e}"
        ) from e
    # ↓ 取数成功后的处理：缺列/解析失败一律穿透（数据契约破坏，绝不静默）
    if "date" in df.columns:
        df["date"] = pd.to_datetime(df["date"])
        df = df.set_index("date").sort_index()
    elif "日期" in df.columns:
        df["日期"] = pd.to_datetime(df["日期"])
        df = df.set_index("日期").sort_index()
    else:
        raise ValueError(
            f"行业指数上游缺日期列 [date/日期]；实得列 {list(df.columns)}"
        )
    # 确保有 close 列（找不到同义列 = 契约破坏，旧实现静默返回残局）
    if "close" not in df.columns:
        for c in df.columns:
            if "收盘" in str(c) or "close" in str(c).lower():
                df = df.rename(columns={c: "close"})
                break
        else:
            raise ValueError(
                f"行业指数上游缺收盘列 [close/收盘价]；实得列 {list(df.columns)}"
            )
    return df


def fetch_industry_spot() -> pd.DataFrame:
    """获取所有行业板块实时行情（涨跌幅排名）— DB优先（当天快照），API补充"""
    from data.database import get_industry_spot, get_industry_spot_latest_date, insert_industry_spot
    from datetime import date
    today = date.today().isoformat()
    # 1) 尝试从 DB 读取今天快照
    latest = get_industry_spot_latest_date()
    if latest == today:
        spot = get_industry_spot(today)
        if not spot.empty:
            return spot
    # 2) DB 无今天数据：从 API 获取
    import akshare as ak
    try:
        df = ak.stock_board_industry_summary_ths()
        if not df.empty:
            try:
                insert_industry_spot(df, today)
            except Exception as e:
                logger.warning("写入 industry_spot（summary）失败: %s", e)
        return df
    except Exception as e:
        # 3) API 失败 → 退回 DB 缓存（即使不是今天）
        if latest:
            return get_industry_spot(latest)
        raise RuntimeError(f"获取行业行情失败: {e}")


def fetch_industry_fund_flow() -> pd.DataFrame:
    """
    获取行业资金流向数据（同花顺源）— DB优先，API补充。
    返回 90 个行业的实时资金流入/流出/净额、涨跌幅等。
    """
    from data.database import get_industry_spot, get_industry_spot_latest_date, insert_industry_spot
    from datetime import date
    today = date.today().isoformat()
    # 1) DB 优先
    latest = get_industry_spot_latest_date()
    if latest == today:
        spot = get_industry_spot(today)
        if not spot.empty and "fund_flow" in spot.columns:
            return spot
    # 2) API
    import akshare as ak
    try:
        df = ak.stock_fund_flow_industry(symbol="即时")
        if not df.empty:
            try:
                insert_industry_spot(df, today)
            except Exception as e:
                logger.warning("写入 industry_spot（fund_flow）失败: %s", e)
        return df
    except Exception as e:
        if latest:
            return get_industry_spot(latest)
        raise RuntimeError(f"获取行业资金流向失败: {e}")


def _get_industry_code(industry_name: str) -> str | None:
    """根据行业名称获取同花顺行业代码"""
    import akshare as ak
    try:
        df = ak.stock_board_industry_name_ths()
        if "name" in df.columns and "code" in df.columns:
            match = df[df["name"] == industry_name]
            if not match.empty:
                return str(match.iloc[0]["code"])
    except Exception as e:
        logger.warning("获取行业代码失败 %s: %s", industry_name, e)
    return None


def _get_ths_v_cookie() -> str:
    """生成同花顺 10jqka 反爬 v 值"""
    import py_mini_racer
    from akshare.stock_feature.stock_board_industry_ths import _get_file_content_ths
    js_code = py_mini_racer.MiniRacer()
    js_code.eval(_get_file_content_ths("ths.js"))
    return js_code.call("v")


def _fetch_industry_stocks_page(code: str, page: int, v_cookie: str) -> list[dict]:
    """获取单页行业成分股（10jqka 分页接口）"""
    import requests
    from bs4 import BeautifulSoup

    url = (
        f"https://q.10jqka.com.cn/thshy/detail/board/{code}"
        f"/field/199112/order/desc/page/{page}/ajax/1/code/{code}"
    )
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Cookie": f"v={v_cookie}",
    }
    r = requests.get(url, headers=headers, timeout=15)
    if r.status_code != 200:
        return []
    return _parse_page_rows(BeautifulSoup(r.content, "lxml", from_encoding="gbk"))


def fetch_industry_stocks(industry_name: str) -> pd.DataFrame:
    """获取某个行业板块的成分股列表 — DB优先，爬虫补充"""
    from data.database import get_industry_stocks_db, is_industry_stocks_cached, insert_industry_stocks

    # 1) DB 检查
    if is_industry_stocks_cached(industry_name):
        cached = get_industry_stocks_db(industry_name)
        if not cached.empty:
            return cached

    # 2) DB 未缓存：从 10jqka 爬取
    import requests
    from bs4 import BeautifulSoup

    code = _get_industry_code(industry_name)
    if code is None:
        raise RuntimeError(f"未找到行业代码: {industry_name}")

    v_cookie = _get_ths_v_cookie()

    url = (
        f"https://q.10jqka.com.cn/thshy/detail/board/{code}"
        f"/field/199112/order/desc/page/1/ajax/1/code/{code}"
    )
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Cookie": f"v={v_cookie}",
    }
    r = requests.get(url, headers=headers, timeout=15)
    if r.status_code != 200:
        raise RuntimeError(f"请求失败: HTTP {r.status_code}")

    soup = BeautifulSoup(r.content, "lxml", from_encoding="gbk")
    pager = soup.find("div", class_="m-pager")
    total_pages = 1
    if pager:
        pages = set()
        for a in pager.find_all("a"):
            p = a.get("page")
            if p and p.isdigit():
                pages.add(int(p))
        if pages:
            total_pages = min(max(pages), 5)

    all_rows = []
    for p in range(1, total_pages + 1):
        if p == 1:
            rows = _parse_page_rows(soup)
        else:
            v_cookie = _get_ths_v_cookie()
            rows = _fetch_industry_stocks_page(code, p, v_cookie)
        all_rows.extend(rows)

    if not all_rows:
        return pd.DataFrame()

    df = pd.DataFrame(all_rows)
    for col in ["现价", "涨跌幅(%)", "涨跌", "涨速(%)", "换手(%)", "量比", "振幅(%)", "市盈率"]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    for col in ["成交额", "流通股", "流通市值"]:
        if col in df.columns:
            df[col] = df[col].apply(_parse_unit_value)
            df = df.rename(columns={col: f"{col}(亿)"})

    # 3) 写入 DB 缓存（持久化，减轻同花顺服务器压力）
    try:
        records = []
        for _, row in df.iterrows():
            rec = {"code": row.get("code", "") or row.get("代码", ""),
                    "name": row.get("name", "") or row.get("名称", "")}
            if rec["code"]:
                records.append(rec)
        if records:
            insert_industry_stocks(industry_name, records)
    except Exception as e:
        logger.warning("写入 industry_stocks 失败 %s: %s", industry_name, e)

    return df


def _parse_unit_value(raw: str) -> float:
    """解析带中文单位的数值字符串 → 亿"""
    import re
    if not isinstance(raw, str):
        return float("nan")
    raw = raw.strip()
    if raw in ("--", "-", "—", ""):
        return float("nan")
    match = re.match(r"([\d.,\-]+)\s*(万亿|亿|万)?", raw)
    if not match:
        return float("nan")
    try:
        val = float(match.group(1).replace(",", ""))
    except ValueError:
        return float("nan")
    unit = match.group(2) or ""
    if unit == "万亿":
        val *= 10000
    elif unit == "万":
        val /= 10000
    return round(val, 4)


def _parse_page_rows(soup) -> list[dict]:
    """从 BeautifulSoup 对象解析表格行"""
    table = soup.find("table", class_="m-table")
    if not table:
        return []
    tbody = table.find("tbody")
    if not tbody:
        return []
    rows = []
    for tr in tbody.find_all("tr"):
        tds = tr.find_all("td")
        if len(tds) < 14:
            continue
        rows.append({
            "序号":     tds[0].get_text(strip=True),
            "代码":     tds[1].get_text(strip=True),
            "名称":     tds[2].get_text(strip=True),
            "现价":     tds[3].get_text(strip=True),
            "涨跌幅(%)": tds[4].get_text(strip=True),
            "涨跌":     tds[5].get_text(strip=True),
            "涨速(%)":  tds[6].get_text(strip=True),
            "换手(%)":  tds[7].get_text(strip=True),
            "量比":     tds[8].get_text(strip=True),
            "振幅(%)":  tds[9].get_text(strip=True),
            "成交额":    tds[10].get_text(strip=True),
            "流通股":    tds[11].get_text(strip=True),
            "流通市值":   tds[12].get_text(strip=True),
            "市盈率":    tds[13].get_text(strip=True),
        })
    return rows


def analyze_industry_rotation() -> pd.DataFrame | None:
    """
    行业轮动分析：基于同花顺行业资金流向实时排名。

    数据来自 10jqka.com.cn 资金流向，覆盖 90 个行业。
    仅支持「即时」模式（ak.stock_fund_flow_industry(symbol="即时")，上游 11 列固定）；
    按**列名**映射（见 _ROTATION_SRC_MAP），不依赖列序。

    返回 DataFrame，按净额（资金净流入）降序排列。
    取数失败（网络/上游异常/空数据）返回 None；上游**缺列**抛 ValueError，响亮失败穿透调用方。
    """
    try:
        import akshare as ak
        # 直接取同花顺即时资金流向原始数据（避免 industry_spot 表列结构不一致导致位置解析错位）
        raw = ak.stock_fund_flow_industry(symbol="即时")
    except Exception:
        # 仅捕获「取数」阶段异常（网络/上游故障）→ 维持既有行为：返回 None
        return None

    if raw is None or raw.empty:
        return None

    # 按列名校验 + 取列 + 重命名：刻意置于 try 之外 —— 缺列必须 raise 穿透到调用方，
    # 绝不被吞成 None（否则上游改版只会表现为「行业轮动页面空白」）。
    missing = [zh for zh in _ROTATION_SRC_MAP if zh not in raw.columns]
    if missing:
        raise ValueError(f"行业资金流上游列缺失 {missing}；实得列 {list(raw.columns)}")

    result = raw[list(_ROTATION_SRC_MAP)].rename(columns=_ROTATION_SRC_MAP).copy()
    result["行业"] = result["行业"].astype(str)
    result["涨跌幅(%)"] = pd.to_numeric(result["涨跌幅(%)"], errors="coerce")
    result["流入资金(亿)"] = pd.to_numeric(result["流入资金(亿)"], errors="coerce").round(2)
    result["流出资金(亿)"] = pd.to_numeric(result["流出资金(亿)"], errors="coerce").round(2)
    result["净额(亿)"] = pd.to_numeric(result["净额(亿)"], errors="coerce").round(2)
    result["领涨股"] = result["领涨股"].astype(str)
    result["领涨股涨幅(%)"] = pd.to_numeric(result["领涨股涨幅(%)"], errors="coerce")

    # 按净额降序排列
    result = result.sort_values("净额(亿)", ascending=False)
    result = result.reset_index(drop=True)
    result["排名"] = range(1, len(result) + 1)
    return result
