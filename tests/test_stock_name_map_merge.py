"""`data.database._stock_name_map_db` 守卫：**stock_info 为主 + screener 缓存补缺**。

## 缺陷（2026-12-12）
旧实现是「二选一」：`stock_info` 里**只要有任意一行**带名字就直接 return，
回退到 screener 的分支**永远走不到**。于是任何 `stock_info` 里缺名字的股票
（新股、或 `industry_db.py:45` 只写了 symbol/industry 的行）在 UI 上永远显示空名。
实测 688825（长鑫科技，科创板新股）诊断表名称列空白，而 screener 缓存里明明有它。

🔴 **表越满，回退越不可能生效** —— 属静默失真。

## 两种缺失都必须覆盖
1. **整行不存在**（新股尚未进 stock_info）
2. **有行但 name 为空**（`industry_db.py:45` 只写 symbol/industry，从不写 name）

## 🔴 证伪力
* 把逻辑改回「有任意一行就 return」→ `test_missing_row_is_filled_from_cache` 与
  `test_empty_name_row_is_filled_from_cache` 立即变红。
* 把优先级改成「screener 覆盖 stock_info」→ `test_stock_info_wins_over_cache` 变红。
* 改成调用 `get_stock_list()`（会联网）→ `test_never_calls_network_fetch` 变红。
"""
from __future__ import annotations

import sys
from pathlib import Path

import duckdb
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import data.database as db


@pytest.fixture(autouse=True)
def _clear_ttl_cache():
    """`get_stock_name_map` 带 300s TTL 缓存；每个用例前清掉，避免互相污染。"""
    db.invalidate_cache()
    yield
    db.invalidate_cache()


def _patch(monkeypatch, stock_info_rows, cache_csv_text=None):
    """把 `_stock_name_map_db` 的两个数据源换成内存桩。

    :param stock_info_rows: `[(symbol, name), ...]`，name 可为 None / ''
    :param cache_csv_text: screener 缓存 CSV 文本；None 表示缓存文件不存在
    """
    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE stock_info(symbol VARCHAR(10) PRIMARY KEY, name VARCHAR(50))")
    for sym, name in stock_info_rows:
        con.execute("INSERT INTO stock_info VALUES (?, ?)", [sym, name])

    monkeypatch.setattr(db, "get_connection", lambda read_only=False: con)
    monkeypatch.setattr(db, "_table_exists", lambda c, t: t == "stock_info")

    class _FakePath:
        def __init__(self, text):
            self._text = text

        def exists(self):
            return self._text is not None

        def __str__(self):
            return "<fake screener cache>"

    fake = _FakePath(cache_csv_text)

    import data.screener as sc
    monkeypatch.setattr(sc, "_CACHE_FILE", fake)

    # 让 open(_CACHE_FILE) 读到桩内容
    if cache_csv_text is not None:
        import builtins
        real_open = builtins.open

        def fake_open(f, *a, **kw):
            if f is fake:
                import io
                return io.StringIO(cache_csv_text)
            return real_open(f, *a, **kw)

        monkeypatch.setattr(builtins, "open", fake_open)

    return con


def test_missing_row_is_filled_from_cache(monkeypatch):
    """🔴 情况 1：整行不存在（新股）→ 必须从 screener 缓存补名。

    证伪点：改回「有任意一行就 return」→ 本条立即变红（688825 会拿不到名字）。
    """
    _patch(
        monkeypatch,
        [("000001", "平安银行"), ("600036", "招商银行")],
        "code,name,price\n000001,平安银行,10.0\n688825,长鑫科技,39.77\n",
    )
    out = db._stock_name_map_db()
    assert out.get("688825") == "长鑫科技", (
        f"新股未从缓存补名！实际 {out.get('688825')!r}（这就是 688825 显示空名的 bug）")


def test_empty_name_row_is_filled_from_cache(monkeypatch):
    """🔴 情况 2：有行但 name 为空（industry_db 只写 industry）→ 同样必须补名。

    证伪点：把 SQL 改回 `WHERE name IS NOT NULL AND name != ''` 且直接 return
    → 本条变红。
    """
    _patch(
        monkeypatch,
        [("000001", "平安银行"), ("688825", None), ("600036", "")],
        "code,name\n688825,长鑫科技\n600036,招商银行\n",
    )
    out = db._stock_name_map_db()
    assert out.get("688825") == "长鑫科技", f"NULL 名字未补: {out.get('688825')!r}"
    assert out.get("600036") == "招商银行", f"空串名字未补: {out.get('600036')!r}"


def test_stock_info_wins_over_cache(monkeypatch):
    """🔴 优先级：stock_info 的有效名**不得**被 screener 覆盖。

    证伪点：把补缺条件从 `code not in out` 改成无条件赋值 → 本条变红。
    只补缺、不覆盖 ⇒ 已有行为逐字不变，无回归风险。
    """
    _patch(
        monkeypatch,
        [("000001", "平安银行")],
        "code,name\n000001,缓存里的另一个名字\n",
    )
    out = db._stock_name_map_db()
    assert out["000001"] == "平安银行", f"stock_info 被缓存覆盖了: {out['000001']!r}"


def test_stock_info_names_are_preserved(monkeypatch):
    """stock_info 原有名字必须逐字保留（回归防线）。"""
    _patch(
        monkeypatch,
        [("000001", "平安银行"), ("600036", "招商银行")],
        "code,name\n688825,长鑫科技\n",
    )
    out = db._stock_name_map_db()
    assert out["000001"] == "平安银行"
    assert out["600036"] == "招商银行"


def test_no_cache_file_does_not_raise(monkeypatch):
    """缓存文件不存在 → 只返回 stock_info 的名字，绝不抛异常。"""
    _patch(monkeypatch, [("000001", "平安银行")], cache_csv_text=None)
    out = db._stock_name_map_db()
    assert out == {"000001": "平安银行"}


def test_empty_stock_info_still_falls_back(monkeypatch):
    """stock_info 整表为空 → 仍能从缓存拿到全部名字（旧的回退能力不能丢）。"""
    _patch(monkeypatch, [], "code,name\n000001,平安银行\n688825,长鑫科技\n")
    out = db._stock_name_map_db()
    assert out.get("000001") == "平安银行"
    assert out.get("688825") == "长鑫科技"


def test_codes_are_zero_padded(monkeypatch):
    """代码必须补零到 6 位（screener 源尤其容易丢前导零）。"""
    _patch(monkeypatch, [("1", "平安银行")], "code,name\n000002,万科A\n")
    out = db._stock_name_map_db()
    assert "000001" in out, f"前导零丢失: {list(out)}"
    assert out["000001"] == "平安银行"
    assert out.get("000002") == "万科A"


def test_blank_cache_names_are_ignored(monkeypatch):
    """缓存里 name 为空的行不得写入（否则会用空串占位，挡住后续补名）。"""
    _patch(
        monkeypatch,
        [("000001", "平安银行")],
        "code,name\n688825,\n600036,招商银行\n",
    )
    out = db._stock_name_map_db()
    assert "688825" not in out, "缓存里的空名不应写入"
    assert out.get("600036") == "招商银行"


def test_never_calls_network_fetch(monkeypatch):
    """🔴 本函数是每次渲染都调的热点路径，**绝不能触发网络抓取**。

    证伪点：把补缺改成调用 `get_stock_list()`（缓存过期时会抓全市场行情）
    → 本条立即变红。
    """
    import data.screener as sc

    called = {"n": 0}

    def _boom(*a, **kw):
        called["n"] += 1
        raise AssertionError("_stock_name_map_db 不得调用 get_stock_list()（会联网）")

    monkeypatch.setattr(sc, "get_stock_list", _boom)
    monkeypatch.setattr(sc, "_fetch_spot_data", _boom)

    _patch(monkeypatch, [("000001", "平安银行")], "code,name\n688825,长鑫科技\n")
    out = db._stock_name_map_db()

    assert called["n"] == 0, "补缺路径触发了网络抓取"
    assert out.get("688825") == "长鑫科技"


def test_malformed_cache_does_not_break(monkeypatch):
    """缓存文件损坏（空文件/无表头）→ 不得抛异常，主路径不受影响。"""
    _patch(monkeypatch, [("000001", "平安银行")], "")
    out = db._stock_name_map_db()
    assert out.get("000001") == "平安银行"
