"""`tools/backfill_stock_names.py` 守卫：只补缺、不覆盖、不破坏 industry。

## 🔴 三条口径（任何一条被破坏都必须变红）
1. **只补缺，绝不覆盖** —— `stock_info` 已有有效名的行一律不动。
2. **不得破坏 `industry` 列** —— `industry_db.py:45` 只写 symbol/industry，
   本工具只写 symbol/name，两条链路必须正交。
3. **不联网** —— 只读本地缓存 CSV。

## 证伪力（2026-12-12 逐条实测）
* 把 `plan_backfill` 改成「无条件覆盖」→ `test_existing_valid_name_is_never_overwritten` 变红 ✅
* 把 `--apply` 默认改成 True → `test_default_is_dry_run` 变红 ✅
* 改成调用 `get_stock_list()` → `test_never_calls_network` 变红 ✅
* ⚠️ 把 UPDATE 换成 `INSERT OR REPLACE (symbol, name)` → **不会变红**：DuckDB 1.5.4
  的 REPLACE 保留未列出列，industry 冲不掉。**这是假守卫**，故改用
  `test_explicit_full_row_rewrite_would_be_caught` 自证「DELETE+INSERT」这类
  真正会丢列的退化**确实**会被抓住。
"""
from __future__ import annotations

import sys
from pathlib import Path

import duckdb

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tools.backfill_stock_names import (
    apply_backfill,
    load_existing,
    plan_backfill,
    read_cache,
)

_DDL = """
CREATE TABLE stock_info (
    symbol      VARCHAR(10)   PRIMARY KEY,
    name        VARCHAR(50),
    market      VARCHAR(10),
    industry    VARCHAR(100),
    listed_date DATE,
    updated_at  TIMESTAMP     DEFAULT CURRENT_TIMESTAMP
)
"""


def _con(rows=()):
    con = duckdb.connect(":memory:")
    con.execute(_DDL)
    for r in rows:
        con.execute(
            "INSERT INTO stock_info(symbol, name, market, industry, listed_date) "
            "VALUES (?, ?, ?, ?, ?)", list(r))
    return con


def _write_cache(tmp_path, rows) -> Path:
    p = tmp_path / "_screener_cache.csv"
    lines = ["code,name,price"] + [f"{c},{n},10.0" for c, n in rows]
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


# ─────────────── 纯函数：计划 ───────────────

def test_missing_row_goes_to_insert():
    """情况 1：整行不存在（新股）→ 归入 to_insert。"""
    ins, upd = plan_backfill({"688825": "长鑫科技"}, existing={})
    assert ins == {"688825": "长鑫科技"}
    assert upd == {}


def test_empty_name_row_goes_to_update():
    """情况 2：有行但 name 为 NULL → 归入 to_update（不是 insert）。"""
    ins, upd = plan_backfill({"688825": "长鑫科技"}, existing={"688825": None})
    assert ins == {}
    assert upd == {"688825": "长鑫科技"}


def test_blank_name_row_goes_to_update():
    """空串名字等同 NULL → 也要补。"""
    ins, upd = plan_backfill({"600036": "招商银行"}, existing={"600036": "  "})
    assert upd == {"600036": "招商银行"}
    assert ins == {}


def test_existing_valid_name_is_never_overwritten():
    """🔴 口径 1：已有有效名 → 绝不覆盖，两边都不出现。

    证伪点：把 `plan_backfill` 改成无条件覆盖 → 本条立即变红。
    """
    ins, upd = plan_backfill(
        {"000001": "缓存里的另一个名字"}, existing={"000001": "平安银行"})
    assert ins == {} and upd == {}, (
        f"已有有效名被覆盖了！insert={ins} update={upd}")


def test_codes_are_zero_padded_in_plan():
    """缓存代码必须补零到 6 位，否则匹配不上库里的 000001。"""
    cache = read_cache_from_text("code,name\n1,平安银行\n")
    ins, _ = plan_backfill(cache, existing={})
    assert "000001" in ins, f"前导零丢失: {list(ins)}"


def read_cache_from_text(text: str) -> dict:
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False,
                                     encoding="utf-8", newline="") as f:
        f.write(text)
        p = Path(f.name)
    try:
        return read_cache(p)
    finally:
        p.unlink(missing_ok=True)


def test_cache_skips_blank_names_and_codes():
    """缓存里空名/空代码的行不得进入计划（否则会写空名进库）。"""
    cache = read_cache_from_text("code,name\n688825,\n,无名\n000001,平安银行\n")
    assert cache == {"000001": "平安银行"}


# ─────────────── 写库：不得破坏 industry ───────────────

def test_industry_is_preserved_on_update():
    """🔴 口径 2：补 name 时 industry 必须原样保留。

    ⚠️ **本条守的是「UPDATE 语句本身」，不是「REPLACE 会不会冲掉列」**：
    实测 DuckDB 1.5.4 的 ``INSERT OR REPLACE`` 保留未列出列，所以把 UPDATE 换成
    REPLACE **不会**让本条变红（2026-12-12 试过，是假守卫）。
    真正的风险是有人把写入改成**显式列全的 REPLACE / DELETE+INSERT**，那才会丢列。
    故另设 `test_explicit_full_row_rewrite_would_be_caught` 用打桩验证本守卫有效。
    """
    con = _con([("688825", None, None, "电子", None)])
    try:
        apply_backfill(con, to_insert={}, to_update={"688825": "长鑫科技"})
        row = con.execute(
            "SELECT name, industry FROM stock_info WHERE symbol='688825'").fetchone()
    finally:
        con.close()
    assert row[0] == "长鑫科技"
    assert row[1] == "电子", f"industry 被冲掉了！实得 {row[1]!r}"


def test_explicit_full_row_rewrite_would_be_caught(monkeypatch):
    """自证：若写入退化成「DELETE + INSERT 只带 symbol/name」，本组守卫确实会红。

    🔴 新建守卫必须先证证伪力（项目铁律）。本条用打桩把 UPDATE 换成
    「DELETE 后整行 INSERT」，验证上面几条 industry 守卫**真能抓住**。
    """
    import tools.backfill_stock_names as m

    con = _con([("688825", None, "SH", "电子", "2025-01-01")])

    class _RewriteConn:
        """模拟「DELETE + INSERT 只带 symbol/name」的退化实现。"""

        def __init__(self, real):
            self._real = real

        def execute(self, sql, params=None):
            s = sql.upper()
            if s.startswith("UPDATE") and "SET NAME" in s:
                name, code = params
                self._real.execute("DELETE FROM stock_info WHERE symbol = ?", [code])
                self._real.execute(
                    "INSERT INTO stock_info(symbol, name) VALUES (?, ?)", [code, name])
                return None
            return self._real.execute(sql, params) if params else self._real.execute(sql)

    try:
        m.apply_backfill(_RewriteConn(con), {}, {"688825": "长鑫科技"})
        row = con.execute(
            "SELECT name, industry, market FROM stock_info WHERE symbol='688825'"
        ).fetchone()
    finally:
        con.close()

    assert row[1] is None, (
        "守卫失效：退化实现把 industry 冲掉了，却没被本组用例发现 —— "
        "说明 industry 守卫是假的")


def test_insert_does_not_touch_other_rows():
    """新增行不得波及**其它**行的 industry。"""
    con = _con([("000001", "平安银行", None, "银行", None)])
    try:
        apply_backfill(con, to_insert={"688825": "长鑫科技"}, to_update={})
        rows = dict(con.execute("SELECT symbol, industry FROM stock_info").fetchall())
    finally:
        con.close()
    assert rows["000001"] == "银行", "新增行冲掉了别行的 industry"
    assert rows["688825"] is None        # 新行本就没有 industry


def test_market_and_listed_date_preserved_on_update():
    """补 name 不得动 market / listed_date。"""
    con = _con([("688825", None, "SH", "电子", "2025-01-01")])
    try:
        apply_backfill(con, {}, {"688825": "长鑫科技"})
        row = con.execute(
            "SELECT name, market, industry, listed_date FROM stock_info "
            "WHERE symbol='688825'").fetchone()
    finally:
        con.close()
    assert row == ("长鑫科技", "SH", "电子", __import__("datetime").date(2025, 1, 1))


def test_apply_is_idempotent():
    """跑两次结果必须相同（第二次应全部跳过，不重复写）。"""
    con = _con([("688825", None, None, "电子", None)])
    try:
        apply_backfill(con, {"000001": "平安银行"}, {"688825": "长鑫科技"})
        existing = load_existing(con)
        ins2, upd2 = plan_backfill(
            {"000001": "平安银行", "688825": "长鑫科技"}, existing)
    finally:
        con.close()
    assert ins2 == {} and upd2 == {}, f"非幂等：第二次仍有计划 insert={ins2} update={upd2}"


# ─────────────── CLI：默认 dry-run / 不联网 ───────────────

def test_default_is_dry_run(tmp_path, monkeypatch, capsys):
    """🔴 默认必须只看不写（口径类写库必须显式 --apply）。

    证伪点：把 `--apply` 的默认值改成 True → 本条变红。
    """
    import tools.backfill_stock_names as m

    cache = _write_cache(tmp_path, [("688825", "长鑫科技")])
    db = tmp_path / "t.duckdb"
    con = duckdb.connect(str(db))
    con.execute(_DDL)
    con.close()

    rc = m.main(["--cache", str(cache), "--db", str(db)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "dry-run" in out

    con = duckdb.connect(str(db), read_only=True)
    try:
        n = con.execute("SELECT COUNT(*) FROM stock_info").fetchone()[0]
    finally:
        con.close()
    assert n == 0, "默认不该写库，却写进去了"


def test_apply_writes(tmp_path, capsys):
    """显式 --apply 才真写。"""
    import tools.backfill_stock_names as m

    cache = _write_cache(tmp_path, [("688825", "长鑫科技")])
    db = tmp_path / "t.duckdb"
    con = duckdb.connect(str(db))
    con.execute(_DDL)
    con.execute("INSERT INTO stock_info(symbol, industry) VALUES ('688825','电子')")
    con.close()

    rc = m.main(["--apply", "--cache", str(cache), "--db", str(db)])
    assert rc == 0

    con = duckdb.connect(str(db), read_only=True)
    try:
        row = con.execute(
            "SELECT name, industry FROM stock_info WHERE symbol='688825'").fetchone()
    finally:
        con.close()
    assert row == ("长鑫科技", "电子")


def test_missing_cache_returns_2(tmp_path, capsys):
    """缓存不存在 → rc=2，且明说不联网。"""
    import tools.backfill_stock_names as m

    rc = m.main(["--cache", str(tmp_path / "nope.csv"),
                 "--db", str(tmp_path / "t.duckdb")])
    assert rc == 2
    assert "不联网" in capsys.readouterr().out


def test_never_calls_network(tmp_path, monkeypatch):
    """🔴 口径 3：本工具绝不能触发网络抓取。

    证伪点：把 read_cache 改成调 `get_stock_list()` → 本条变红。
    """
    import data.screener as sc
    import tools.backfill_stock_names as m

    def _boom(*a, **kw):
        raise AssertionError("回填工具不得联网")

    monkeypatch.setattr(sc, "get_stock_list", _boom)
    monkeypatch.setattr(sc, "_fetch_spot_data", _boom)

    cache = _write_cache(tmp_path, [("688825", "长鑫科技")])
    db = tmp_path / "t.duckdb"
    con = duckdb.connect(str(db))
    con.execute(_DDL)
    con.close()

    assert m.main(["--apply", "--cache", str(cache), "--db", str(db)]) == 0
