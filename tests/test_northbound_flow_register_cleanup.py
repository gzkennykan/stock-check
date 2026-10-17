"""M14-C —— ``insert_northbound_flow`` 的 ``write_df`` 注册异常安全守卫。

纯 monkeypatch / 临时内存库：**不联网、不写生产库**（``get_connection`` 被整体换掉，
生产库 ``DB_PATH`` 全程不被触碰）。

根因（为什么必须有这个文件）
----------------------------
``insert_northbound_flow`` 原实现里 ``conn.unregister("write_df")`` 只在
``conn.execute`` **成功之后**才执行：df 缺列（如缺 ``net_flow``）→ INSERT 抛
``duckdb.BinderException`` → 直接跳到外层 ``finally: conn.close()``，而
``get_connection()`` 返回的 ``_SharedConnection`` 的 ``close()`` 是 **no-op**
⇒ ``write_df`` 注册**残留在进程级单例连接上**，跨调用污染。

实测语义（duckdb 1.5.4，写死在守卫设计里）
------------------------------------------
* 重复 ``conn.register("write_df", df)`` 同名 → **静默替换** ⇒ 残留注册不会让
  下一次调用直接失败（「先坏后好」场景第二次调用照样成功）；
* 因此本守卫的变异敏感性来自**直接探测注册残留**（异常路径后 ``write_df``
  不得仍可查询），而不是依赖「第二次调用失败」这种不存在的现象；
* ``BinderException`` **不会**使连接失效（只有 ``COMMIT`` FATAL 才会），
  异常后连接仍可正常执行语句。

🔴 证伪力映射（把下列实现改坏，对应断言必变红 —— 请勿删除这些用例）
--------------------------------------------------------------------
* 去掉 register/unregister 的 ``try/finally``（恢复「unregister 可能被跳过」）
  → ``test_exception_path_leaves_no_write_df_registration`` 变红
    （异常路径后泄漏探针仍查到 ``write_df``）。
* 正常路径用例（``test_normal_path_return_value_and_dedup``）对上述变异**不敏感**
  （happy path 本来就成对注销）——它锁的是「修复不得改变现有语义」：
  返回值 = 去重过滤后的 ``len(df)``。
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

# northbound_flow 的业务写入列（与 insert_northbound_flow 的 SQL 逐字一致）。
_FLOW_COLUMNS = (
    "trade_date", "total_buy", "total_sell", "net_flow",
    "sh_buy", "sh_sell", "sz_buy", "sz_sell",
)


# ───────────────────────────── 测试桩 ─────────────────────────────

def _flow_df(dates) -> pd.DataFrame:
    """列齐全的北向日资金 df（``trade_date`` 口径与生产一致：``pd.to_datetime``）。"""
    dates = list(dates)
    return pd.DataFrame({
        "trade_date": pd.to_datetime(dates),
        "total_buy": [100.0] * len(dates),
        "total_sell": [80.0] * len(dates),
        "net_flow": [20.0] * len(dates),
        "sh_buy": [60.0] * len(dates),
        "sh_sell": [50.0] * len(dates),
        "sz_buy": [40.0] * len(dates),
        "sz_sell": [30.0] * len(dates),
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

    与 ``test_northbound_summary.py`` 同款：``_SharedConnection.close()`` 是 no-op
    ⇒ ``insert_northbound_flow`` 内的 ``conn.close()`` 不会真关闭它，同一次测试内
    两次 insert 之间数据与连接状态得以保留；生产库全程不被触碰。
    """
    raw = duckdb.connect(":memory:")
    shared = db._SharedConnection(raw)
    monkeypatch.setattr(db, "get_connection", lambda read_only=False: shared)
    yield shared
    raw.close()


# ───────────────────── 1. 承重用例：异常路径不得残留注册 ─────────────────────

def test_exception_path_leaves_no_write_df_registration(mem_db):
    """🔴 承重用例（M14-C 核心）。

    ① 缺列 df → ``insert_northbound_flow`` 必须**响亮抛错**（BinderException）；
    ② 异常路径后 ``write_df`` 不得残留在共享连接上（泄漏探针 —— 变异敏感点）；
    ③ 异常不使连接失效（``SELECT 1`` 仍可用）；
    ④ 同一连接上后续列齐全的调用必须成功且返回正确行数（污染场景不复发）。
    """
    bad = _flow_df(["2026-10-01"]).drop(columns=["net_flow"])
    with pytest.raises(duckdb.BinderException):
        db.insert_northbound_flow(bad)

    # ② 异常路径的清理必须已执行（未修时此处查到残留注册 → 红）
    assert not _write_df_registered(mem_db), (
        "BinderException 路径跳过了 conn.unregister('write_df')，"
        "注册残留在进程级单例连接上（M14-C 回归）"
    )

    # ③ BinderException 不使连接失效（COMMIT FATAL 才会；此处不得出现）
    assert mem_db.execute("SELECT 1").fetchone() == (1,), (
        "异常后连接不可用 —— 若实例失效需如实报告，不得静默跳过"
    )

    # ④ 同连接上的后续正常调用：成功且行数正确、数据落库
    good = _flow_df(["2026-10-02"])
    assert db.insert_northbound_flow(good) == 1
    assert db.get_northbound_flow_db().shape[0] == 1


# ───────────────────── 2. 正常路径：语义逐字不变 ─────────────────────

def test_normal_path_return_value_and_dedup(mem_db):
    """列齐全时：返回值 = **去重过滤后**的 ``len(df)``；已存在的 trade_date 被过滤。

    本用例对「try/finally 变异」不敏感（happy path 本来就成对注销），
    存在意义是锁死「修复不得改变现有语义」。
    """
    first = _flow_df(["2026-10-01", "2026-10-02"])
    assert db.insert_northbound_flow(first) == 2
    assert db.get_northbound_flow_db().shape[0] == 2

    # 已存在的 2026-10-01 被 existing_dates 过滤 → 返回值是过滤后的行数 1
    second = _flow_df(["2026-10-01", "2026-10-03"])
    assert db.insert_northbound_flow(second) == 1
    assert db.get_northbound_flow_db().shape[0] == 3

    # 全部被过滤 → 返回 0，且不得留下任何注册
    dup_only = _flow_df(["2026-10-01"])
    assert db.insert_northbound_flow(dup_only) == 0
    assert not _write_df_registered(mem_db)


def test_empty_df_returns_zero_without_register(mem_db):
    """空 df → 提前返回 0，不得注册 write_df（早退路径同样不得泄漏）。"""
    assert db.insert_northbound_flow(pd.DataFrame()) == 0
    assert not _write_df_registered(mem_db)


if __name__ == "__main__":       # pragma: no cover - 手动自检入口
    import subprocess
    raise SystemExit(subprocess.call([sys.executable, "-m", "pytest", __file__, "-q"]))
