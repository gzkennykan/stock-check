"""龙虎榜去重缺陷 —— 防回退守卫（**完全不联网、不写生产库**）。

背景
----
``lhb_daily`` 表长期卡在旧日期、永不更新。根因链：

1. ``data.lhb._fetch_lhb_jgmx_sina`` 的上游（新浪机构明细）对同一只股票同一日
   **重复返回**（实测 2026-10-09 有 ``000678/002487/002866/300981``）——而它是三个
   ``_fetch_*_sina`` 里**唯一没去重**的（兄弟 ``_fetch_lhb_daily_sina`` /
   ``_fetch_lhb_ggtj_sina`` 都有 ``drop_duplicates(subset="code", keep="first")``）。
2. ``get_lhb_daily`` 用 ``merge(..., on="code")`` 合并三源 → 重复 code 被**笛卡尔膨胀**，
   ``(symbol, trade_date)`` 出现重复。
3. ``insert_lhb_daily(merged)`` 撞主键 ``(symbol, trade_date)``
   （PK 定义 ``data/database.py:508``）→ 抛 ``ConstraintException`` → **整批 0 行入库**。
4. 更糟：该调用被 ``try/except`` 包住，异常被吞成 ``logger.warning``
   → 调用方以为「写成功了」，实际一行没写。这就是表被卡住数周的机制。

本文件用 monkeypatch 把三个 ``_fetch_*_sina`` 与 ``insert_lhb_daily`` 全部替换掉，
**零网络、零真实写库**，逐条钉死上述实现。

🔴 证伪力映射（把下列实现回退，对应断言必变红 —— 请勿删除这些用例）
--------------------------------------------------------------------------------
* 去掉 ``_fetch_lhb_jgmx_sina`` 末尾的 ``drop_duplicates(subset="code")``
    → ``test_jgmx_dedupes_duplicate_codes`` 变红（重复 code 原样透出）。
* 去掉 ``get_lhb_daily`` 里 insert 前的兜底 ``drop_duplicates``
    → ``test_merged_rows_unique_on_pk`` 变红（交给 insert 的 df 在 (symbol,trade_date) 上不唯一）。
* 把 ``get_lhb_daily`` 里写库失败的 ``except`` 改回**静默**（只 logger / ``pass``）
    → ``test_insert_failure_is_visible_not_swallowed`` 变红（stdout 无失败输出）。
"""
from __future__ import annotations

import sys
import types
from datetime import datetime
from pathlib import Path

import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import data.database as dbmod  # noqa: E402
import data.lhb as lhb  # noqa: E402

# 实测的 4 个重复 code（2026-10-09，新浪机构明细源）
DUP_CODES = ["000678", "002487", "002866", "300981"]

_DATE = "20261009"


def _raw_jgmx_rows():
    """构造新浪机构明细的「原始返回」（5 列，按列名被解析）。

    含 4 个重复 code（各 2 行）+ 1 个正常 code；日期必须等于「今天」以通过当天过滤。
    """
    today = datetime.now().strftime("%Y-%m-%d")
    rows = []
    for c in DUP_CODES:
        rows.append([c, f"name_{c}", today, 1.0, 2.0])
        rows.append([c, f"name_{c}", today, 999.0, 888.0])   # 同 (code,date) 的重复行
    rows.append(["600000", "name_600000", today, 3.0, 4.0])
    # 🔴 列名必须是 akshare stock_lhb_jgmx_sina 的**真实上游列名**（M14-A 起按列名取列，
    #    位置取列时代的假列名会让缺列检查响亮失败）。
    return pd.DataFrame(rows, columns=["股票代码", "股票名称", "交易日期", "机构席位买入额", "机构席位卖出额"])


def _make_daily(codes):
    """构造 ``_fetch_lhb_daily_sina`` 的产出（每日榜，code 唯一）。"""
    n = len(codes)
    return pd.DataFrame({
        "code": list(codes),
        "name": ["n"] * n,
        "close": [1.0] * n,
        "pct_change": [0.0] * n,
        "volume": [1.0] * n,
        "turnover": [1.0] * n,
        "reason": ["r"] * n,
    })


def _fake_akshare_jgmx(monkeypatch, raw_df):
    """把 ``akshare.stock_lhb_jgmx_sina`` 换成返回固定 raw_df 的桩（不导入真 akshare）。"""
    fake = types.ModuleType("akshare")
    fake.stock_lhb_jgmx_sina = lambda: raw_df
    monkeypatch.setitem(sys.modules, "akshare", fake)


# ══════════════════════ 1. 根因：jgmx 必须按 code 去重 ══════════════════════

def test_jgmx_dedupes_duplicate_codes(monkeypatch):
    """``_fetch_lhb_jgmx_sina`` 必须对重复 code 去重（keep=first），与兄弟函数同口径。

    证伪点：去掉该函数的 ``drop_duplicates`` → 返回 9 行且 ``code`` 不唯一 → 红。
    """
    _fake_akshare_jgmx(monkeypatch, _raw_jgmx_rows())

    out = lhb._fetch_lhb_jgmx_sina()

    assert "date" not in out.columns, "去重后仍应丢弃 date 列"
    assert out["code"].is_unique, f"jgmx 未去重：{out['code'].tolist()}"
    assert len(out) == len(DUP_CODES) + 1, f"期望 5 个唯一 code，实得 {len(out)}"
    assert set(DUP_CODES).issubset(set(out["code"]))
    # keep="first" 语义：保留 API 首行（inst_buy=1.0, inst_sell=2.0）
    row = out[out["code"] == DUP_CODES[0]].iloc[0]
    assert row["inst_buy"] == 1.0 and row["inst_sell"] == 2.0


# ══════════════════════ 2. 兜底：交给 insert 的 df 必须在 PK 上唯一 ══════════════════════

def test_merged_rows_unique_on_pk(monkeypatch):
    """daily 76 行 + jgmx 含 4 个重复 code → 交给 insert 的 df 在 (symbol,trade_date) 上唯一。

    merged 此刻列名是 ``code``/``date``（``insert_lhb_daily`` 内部再重命名为
    ``symbol``/``trade_date``），故等价于按主键去重。

    证伪点：去掉 get_lhb_daily 里 insert 前的兜底 ``drop_duplicates`` → merged 膨胀成 80 行
    且 (code,date) 不唯一 → 红。
    """
    daily_codes = [f"{i:06d}" for i in range(76)]
    for i, c in enumerate(DUP_CODES):        # 把 4 个重复 code 放进 daily（各出现 1 次）
        daily_codes[i] = c
    assert len(set(daily_codes)) == 76

    monkeypatch.setattr(lhb, "_fetch_lhb_daily_sina", lambda date: _make_daily(daily_codes))
    monkeypatch.setattr(lhb, "_fetch_lhb_ggtj_sina", lambda symbol="5": pd.DataFrame())
    # 故意返回**未去重**的 jgmx（模拟上游脏数据），逼出兜底逻辑
    monkeypatch.setattr(
        lhb, "_fetch_lhb_jgmx_sina",
        lambda: pd.DataFrame({
            "code": DUP_CODES + DUP_CODES,
            "inst_buy": [1.0] * 8,
            "inst_sell": [2.0] * 8,
        }),
    )
    monkeypatch.setattr(dbmod, "get_lhb_daily_db", lambda trade_date=None: pd.DataFrame())

    captured = {}

    def _spy_insert(df):
        captured["df"] = df.copy()
        return len(df)

    monkeypatch.setattr(dbmod, "insert_lhb_daily", _spy_insert)

    lhb.get_lhb_daily(date=_DATE, force_refresh=True)

    assert "df" in captured, "insert_lhb_daily 未被调用"
    got = captured["df"]
    assert len(got) == 76, f"兜底去重后应为 76 行（每只票每日一条），实得 {len(got)}"
    assert got.duplicated(subset=["code", "date"]).sum() == 0, "交给 insert 的 df 在 PK 上仍有重复"
    for c in DUP_CODES:
        assert (got["code"] == c).sum() == 1, f"重复 code {c} 应为 1 行"


# ══════════════════════ 3. 写库失败必须可见（不得静默吞） ══════════════════════

def test_insert_failure_is_visible_not_swallowed(monkeypatch, capsys):
    """``insert_lhb_daily`` 抛异常时，必须在 stdout 留下可见的失败记录（且不中断调用）。

    证伪点：把该处 ``except`` 改回静默（``except Exception: pass`` / 仅 logger.warning）
    → stdout 无 ``[lhb]`` 输出 → 红。
    """
    monkeypatch.setattr(lhb, "_fetch_lhb_daily_sina", lambda date: _make_daily(["000678", "002487"]))
    monkeypatch.setattr(lhb, "_fetch_lhb_ggtj_sina", lambda symbol="5": pd.DataFrame())
    monkeypatch.setattr(lhb, "_fetch_lhb_jgmx_sina", lambda: pd.DataFrame())
    monkeypatch.setattr(dbmod, "get_lhb_daily_db", lambda trade_date=None: pd.DataFrame())

    def _boom(df):
        raise RuntimeError('duplicate key "002487, 2026-10-09"')

    monkeypatch.setattr(dbmod, "insert_lhb_daily", _boom)

    result = lhb.get_lhb_daily(date=_DATE, force_refresh=True)

    out = capsys.readouterr().out
    assert "[lhb]" in out, f"写库失败未在 stdout 可见：out={out!r}"
    assert "lhb_daily" in out and "002487" in out, f"失败输出未含异常原文：out={out!r}"
    # 非阻断：取数成功，仍应返回 merged
    assert len(result) == 2
