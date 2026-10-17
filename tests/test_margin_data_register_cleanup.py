"""M15-A —— ``insert_margin_data`` 的 ``write_df`` 注册异常安全守卫。

纯 monkeypatch / 临时内存库：**不联网、不写生产库**（``get_connection`` 被整体换掉，
生产库 ``DB_PATH`` 全程不被触碰）。

根因（为什么必须有这个文件）
----------------------------
``insert_margin_data`` 原实现里 ``conn.unregister("write_df")`` 只在
``conn.execute`` **成功之后**才执行：df 缺列（如缺 ``net_margin``）→ INSERT 抛
``duckdb.BinderException`` → 直接跳到外层 ``finally: conn.close()``，而
``get_connection()`` 返回的 ``_SharedConnection`` 的 ``close()`` 是 **no-op**
⇒ ``write_df`` 注册**残留在进程级单例连接上**，跨调用污染。

本缺陷与 M14-C（``insert_northbound_flow``，已提交 ``21a264a``）为同族第二例；
``insert_northbound_summary`` 的 docstring 所述「删除用独立名注册，避免与
``_explicit_insert`` 内部对 ``write_df`` 的注册/注销冲突」正是该残留问题的由来。

实测语义（duckdb 1.5.4，写死在守卫设计里）
------------------------------------------
* 重复 ``conn.register("write_df", df)`` 同名 → **静默替换** ⇒ 残留注册不会让
  下一次调用直接失败（「先坏后好」场景第二次调用照样成功）；
* 因此本守卫的变异敏感性来自**直接探测注册残留**（异常路径后 ``write_df``
  不得仍可查询），而不是依赖「第二次调用失败」这种不存在的现象；
* ``BinderException`` **不会**使连接失效（只有 ``COMMIT`` FATAL 才会），
  异常后连接仍可正常执行语句；
* 去重键是二元组 ``(trade_date, market)``（PK），market 不同的同日数据**不**
  算重复（见 ``test_normal_path_return_value_and_dedup``）。

🔴 证伪力映射（把下列实现改坏，对应断言必变红 —— 请勿删除这些用例）
--------------------------------------------------------------------
* 去掉 register/unregister 的 ``try/finally``（恢复「unregister 可能被跳过」）
  → ``test_exception_path_leaves_no_write_df_registration`` 变红
    （异常路径后泄漏探针仍查到 ``write_df``）。
* 正常路径用例（``test_normal_path_return_value_and_dedup``）对上述变异**不敏感**
  （happy path 本来就成对注销）——它锁的是「修复不得改变现有语义」：
  返回值 = 去重（按 ``(trade_date, market)`` 二元组）过滤后的 ``len(df)``。
* 空 df 早退用例（``test_empty_df_returns_zero_without_register``）对上述变异
  **不敏感**（早退发生在 register 之前）——它锁的是空 df 早退语义不被破坏。
"""
from __future__ import annotations

import sys
from pathlib import Path

import duckdb
import pandas as pd
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import data.database as db

# margin_data 的业务写入列（与 insert_margin_data 的 SQL 逐字一致）。
_MARGIN_COLUMNS = (
    "trade_date", "market", "margin_balance", "margin_buy",
    "short_balance", "short_sell", "net_margin",
)


# ───────────────────────────── 测试桩 ─────────────────────────────

def _margin_df(dates, market: str = "SSE") -> pd.DataFrame:
    """列齐全的两融 df（``trade_date`` 口径与生产一致：``pd.to_datetime``）。

    生产调用方 ``data/margin.py`` 的 ``db_df`` 同样是 datetime64 的 ``trade_date``
    + 字符串 ``market``；此处用 ``SSE``/``SZSE`` 两个 market 以便验证
    ``(trade_date, market)`` 二元组去重语义。
    """
    dates = list(dates)
    return pd.DataFrame({
        "trade_date": pd.to_datetime(dates),
        "market": [market] * len(dates),
        "margin_balance": [1e12] * len(dates),
        "margin_buy": [5e10] * len(dates),
        "short_balance": [8e11] * len(dates),
        "short_sell": [3e10] * len(dates),
        "net_margin": [2e10] * len(dates),
    })


def _write_df_registered(conn) -> bool:
    """探测 ``write_df`` 视图是否仍注册在连接上（异常路径泄漏的直接证据）。

    未注册时查询抛 ``duckdb.CatalogException``（``duckdb.Error`` 子类）。
    """
    try:
        conn.execute("SELECT * FROM write_df").fetchall()
    except duckdb.Error:
        return False
    return True


@pytest.fixture
def mem_db(monkeypatch):
    """把 ``data.database.get_connection`` 换成一条**内存库**共享连接。

    与 ``test_northbound_flow_register_cleanup.py`` 同款：
    ``_SharedConnection.close()`` 是 no-op ⇒ ``insert_margin_data`` 内的
    ``conn.close()`` 不会真关闭它，同一次测试内两次 insert 之间数据与连接
    状态得以保留；生产库全程不被触碰。
    """
    raw = duckdb.connect(":memory:")
    shared = db._SharedConnection(raw)
    monkeypatch.setattr(db, "get_connection", lambda read_only=False: shared)
    yield shared
    raw.close()


# ───────────────────── 1. 承重用例：异常路径不得残留注册 ─────────────────────

def test_exception_path_leaves_no_write_df_registration(mem_db):
    """🔴 承重用例（M15-A 核心，对 try/finally 变异敏感）。

    ① 缺列 df（缺 ``net_margin``）→ ``insert_margin_data`` 必须**响亮抛错**
       （BinderException）；
    ② 异常路径后 ``write_df`` 不得残留在共享连接上（泄漏探针 —— 变异敏感点）；
    ③ 异常不使连接失效（``SELECT 1`` 仍可用）；
    ④ 同一连接上后续列齐全的调用必须成功且返回正确行数（污染场景不复发）。
    """
    bad = _margin_df(["2026-10-01"]).drop(columns=["net_margin"])
    with pytest.raises(duckdb.BinderException):
        db.insert_margin_data(bad)

    # ② 异常路径的清理必须已执行（未修时此处查到残留注册 → 红）
    assert not _write_df_registered(mem_db), (
        "BinderException 路径跳过了 conn.unregister('write_df')，"
        "注册残留在进程级单例连接上（M14-C 同族回归，M15-A）"
    )

    # ③ BinderException 不使连接失效（COMMIT FATAL 才会；此处不得出现）
    assert mem_db.execute("SELECT 1").fetchone() == (1,), (
        "异常后连接不可用 —— 若实例失效需如实报告，不得静默跳过"
    )

    # ④ 同连接上的后续正常调用：成功且行数正确、数据落库
    good = _margin_df(["2026-10-02"])
    assert db.insert_margin_data(good) == 1
    assert db.get_margin_data_db().shape[0] == 1


# ───────────────────── 2. 正常路径：语义逐字不变 ─────────────────────

def test_normal_path_return_value_and_dedup(mem_db):
    """列齐全时：返回值 = **去重过滤后**的 ``len(df)``；已存在的
    ``(trade_date, market)`` 二元组被过滤（market 不同不算重复）。

    本用例对「try/finally 变异」不敏感（happy path 本来就成对注销），
    存在意义是锁死「修复不得改变现有语义」。
    """
    # 同一交易日两个 market → 2 行（二元组去重，market 不同不互斥）
    first = pd.concat([
        _margin_df(["2026-10-01"], market="SSE"),
        _margin_df(["2026-10-01"], market="SZSE"),
    ], ignore_index=True)
    assert db.insert_margin_data(first) == 2
    assert db.get_margin_data_db().shape[0] == 2

    # (2026-10-01, SSE) 已存在被过滤，(2026-10-02, SSE) 是新行 → 返回 1
    second = pd.concat([
        _margin_df(["2026-10-01"], market="SSE"),
        _margin_df(["2026-10-02"], market="SSE"),
    ], ignore_index=True)
    assert db.insert_margin_data(second) == 1
    assert db.get_margin_data_db().shape[0] == 3

    # 全部被过滤 → 返回 0，且不得留下任何注册
    dup_only = _margin_df(["2026-10-01"], market="SSE")
    assert db.insert_margin_data(dup_only) == 0
    assert not _write_df_registered(mem_db)


def test_empty_df_returns_zero_without_register(mem_db):
    """空 df → 提前返回 0，不得注册 write_df（早退路径同样不得泄漏）。

    本用例对「try/finally 变异」不敏感（早退发生在 register 之前），
    锁的是空 df 早退语义不被破坏。
    """
    assert db.insert_margin_data(pd.DataFrame()) == 0
    assert not _write_df_registered(mem_db)


if __name__ == "__main__":       # pragma: no cover - 手动自检入口
    import subprocess
    raise SystemExit(subprocess.call([sys.executable, "-m", "pytest", __file__, "-q"]))
