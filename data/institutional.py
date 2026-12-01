"""机构行为评分（A1'）—— 基于龙虎榜「机构专用席位」净买卖方向。

## 为什么要重写
旧实现（`tabs/tab_workflow.py:871-882`）只用两个**静态快照**：
「早封板涨停池」与「资金TOP20∩候选池」，二者在流水线中段算一次就不再更新，
导致绝大多数候选股结构性地拿 0 分（用户反馈"机构行为都是 0"）。

## 依据（2026-12-01 事件研究，2026 年以来 13,604 次龙虎榜）
| 分组 | 样本 | 未来 5 日超额 |
|---|---|---|
| 机构净买（inst_net>0） | 429 | **+1.06%** |
| 机构净卖（inst_net<0） | 598 | **-2.32%** |
| 机构持平=纯游资 | 12,577 | -1.42% |
| 全部上榜 | 13,604 | -1.39% |

⇒ 方向由「机构在买还是在卖」决定，**不能笼统把龙虎榜当负向**（旧结论只适用于游资）。
⇒ 连板/封单**不加分**（属游资过热，与系统"剔除近 30 日上榜股"的结论一致）。

## 🔴 单位
`lhb_daily.inst_buy / inst_sell / net_buy` 的单位是**万元**
（实测 max(inst_buy)=178,193 → 17.8 亿）。本模块统一换算成**元**后对外暴露，
调用方不要再乘除 1e4。

## 分数口径（-3 ~ +5）
| 条件 | 分 |
|---|---|
| 机构净买 > 1 亿 | +5 |
| > 5,000 万 | +4 |
| > 2,000 万 | +3 |
| > 500 万 | +2 |
| > 0 | +1 |
| < -5,000 万 | -3 |
| < 0（小额净卖） | -1 |
| =0 但上过榜（纯游资） | -1 |
| 窗口内没上过榜 | 0（且 has_event=False，UI 显示「—」） |
"""
from __future__ import annotations

__all__ = ["LOOKBACK_DAYS", "compute_insti_scores", "score_from_lhb"]

LOOKBACK_DAYS = 20

#: lhb_daily 金额列单位（万元）→ 元
_WAN = 10000.0


def score_from_lhb(inst_net_yuan: float, n_times: int) -> tuple[int, str]:
    """纯函数：由「机构净买(元)」与「上榜次数」算分。

    :return: ``(score, kind)``，``kind`` ∈ {``buy``, ``sell``, ``retail``, ``none``}
    """
    n_times = int(n_times or 0)
    if n_times <= 0:
        return 0, "none"

    net = float(inst_net_yuan or 0.0)
    if net > 1e8:
        return 5, "buy"
    if net > 5e7:
        return 4, "buy"
    if net > 2e7:
        return 3, "buy"
    if net > 5e6:
        return 2, "buy"
    if net > 0:
        return 1, "buy"
    if net < -5e7:
        return -3, "sell"
    if net < 0:
        return -1, "sell"
    return -1, "retail"          # 上榜但机构净额恰为 0 → 纯游资


def compute_insti_scores(asof=None, lookback: int = LOOKBACK_DAYS) -> dict[str, dict]:
    """批量算全市场机构行为分（**一次查询**，不做逐股查询）。

    🔴 **必须复用应用的单例连接**（``data.database.get_connection``），
    不能用 ``duckdb.connect(read_only=True)`` 另开一个：
    Streamlit 应用全程以读写方式占用库（DuckDB 单写者），另开连接会抛
    ``IOException: 另一个程序正在使用此文件`` → 调用方若静默兜底成空 dict，
    界面上就会"整列都是 —"，而真正原因是查询根本没跑成
    （2026-12-01 就踩了这个坑）。

    :param asof: 截止交易日；None 取库内最新交易日
    :param lookback: 回看的**交易日**个数（取 daily_kline 的最近 N 个交易日）
    :return: ``{symbol: {"score","has_event","inst_net","n_times","kind"}}``
        ``inst_net`` 单位是**元**。
    :raises Exception: 数据库不可用/被其它进程独占时**原样抛出**，
        由调用方决定如何提示；**禁止在这里静默返回空 dict**。
    """
    from data.database import get_connection

    con = get_connection(read_only=True)
    # 不 close：它是进程级单例，close() 本身是 no-op（见 data/database.py）

    if asof is None:
        row = con.execute("SELECT MAX(trade_date) FROM daily_kline").fetchone()
        if not row or row[0] is None:
            return {}
        asof = row[0]

    dates = [r[0] for r in con.execute(
        "SELECT DISTINCT trade_date FROM daily_kline "
        "WHERE trade_date <= CAST(? AS DATE) "
        "ORDER BY trade_date DESC LIMIT ?", [asof, int(lookback)]).fetchall()]
    if not dates:
        return {}
    d_start, d_end = dates[-1], dates[0]

    rows = con.execute("""
        SELECT symbol,
               SUM(COALESCE(inst_buy,0) - COALESCE(inst_sell,0)) * ? AS inst_net_yuan,
               COUNT(*) AS n_times
        FROM lhb_daily
        WHERE trade_date BETWEEN CAST(? AS DATE) AND CAST(? AS DATE)
        GROUP BY symbol
    """, [_WAN, d_start, d_end]).fetchall()

    out: dict[str, dict] = {}
    for sym, net, n in rows:
        score, kind = score_from_lhb(net, n)
        out[str(sym)] = {
            "score": score,
            "has_event": True,
            "inst_net": float(net or 0.0),
            "n_times": int(n or 0),
            "kind": kind,
        }
    return out


def composite_score(tech: float, flow: float, funda: float, insti: int) -> float:
    """综合分 = 基础分（技术/资金/基本面，满分 90 归一到 100）+ 机构行为有向分。

    :param tech: 技术面原始分（0-70）
    :param flow: 资金面原始分（0-40）
    :param funda: 基本面原始分（0-28）
    :param insti: 机构行为有向分（-3 ~ +5；无事件传 0）
    :return: 0-100 的综合分（保留 1 位）
    """
    base = (float(tech) / 70 * 40
            + float(flow) / 40 * 30
            + float(funda) / 28 * 20) / 0.9
    return round(max(0.0, min(100.0, base + int(insti))), 1)


def describe(entry: dict | None) -> list[tuple[str, str]]:
    """把评分条目翻成 UI 明细行（供 diagnosis_section 使用）。"""
    if not entry or not entry.get("has_event"):
        return [("窗口内无龙虎榜记录", "")]
    net_yi = entry.get("inst_net", 0.0) / 1e8
    kind = entry.get("kind")
    label = {"buy": "机构净买", "sell": "机构净卖", "retail": "纯游资上榜"}.get(kind, "")
    items = [(f"{label} {net_yi:+.2f} 亿（近 20 日）", "")]
    items.append((f"上榜 {entry.get('n_times', 0)} 次", ""))
    return items
