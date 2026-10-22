"""等值查静默丢行哨兵 `check_index_integrity` 回归测试。

故障背景见 `data/database.py::check_index_integrity` 的注释：DuckDB
filter_pushdown + 过期行组 zone-map 会让 `WHERE symbol = ?` 静默返回空集。

本文件全部使用**临时目录里自建的 DuckDB 文件**，不触碰生产库（daily_kline
现在存的是前复权价，任何写入都会破坏全库）。

要点：
  * 健康库 → ok=True，bad_* 空，抽查计数正确；
  * 注入不一致（monkeypatch 伪造「等值查丢行」）→ ok=False、bad_* 非空；
  * symbol 与 trade_date **两列都覆盖**（只查一列会漏判）；
  * CLI 退出码：健康 → 0，不一致 → 2（真起子进程验证）。
"""
import datetime as _dt
import json
import subprocess
import sys
from pathlib import Path

import duckdb
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import data.database as dbmod  # noqa: E402

CLI = _ROOT / "tools" / "check_db_integrity.py"

_SYMBOLS = ("600000", "000001", "601123")
_DATES = (_dt.date(2024, 1, 2), _dt.date(2024, 1, 3), _dt.date(2024, 6, 28))
_ROWS = len(_SYMBOLS) * len(_DATES)


def _make_db(path: Path) -> int:
    """建一个干净的小库（每个 symbol×trade_date 一行），返回行数。"""
    con = duckdb.connect(str(path))
    try:
        con.execute(
            "CREATE TABLE daily_kline "
            "(symbol VARCHAR, trade_date DATE, close DOUBLE)"
        )
        con.executemany(
            "INSERT INTO daily_kline VALUES (?, ?, ?)",
            [(s, d, 10.0) for s in _SYMBOLS for d in _DATES],
        )
    finally:
        con.close()
    return _ROWS


class _ZeroRel:
    """伪造「等值查命中 0 行」的结果对象（模拟 filter_pushdown 整块跳过）。"""

    def fetchone(self):
        return (0,)

    def fetchall(self):
        return []

    def df(self):
        return None


class FaultConn:
    """包装真连接，仅把 daily_kline 上的等值谓词查询伪造为 0 行。

    范围查（`>= ? AND <= ?`）照常走真连接 —— 正是哨兵的基准真值来源。
    """

    def __init__(self, real):
        self._real = real

    def execute(self, query, params=()):
        if "symbol = ?" in query or "trade_date = ?" in query:
            return _ZeroRel()
        if params:
            return self._real.execute(query, params)
        return self._real.execute(query)

    def __getattr__(self, name):
        return getattr(self._real, name)


# ────────────────────────── 健康库 ──────────────────────────

def test_healthy_db_reports_ok(tmp_path, monkeypatch):
    """健康库：ok=True，两列都抽查到，计数正确，db_size 字段齐全。"""
    db = tmp_path / "ok.duckdb"
    n = _make_db(db)
    monkeypatch.setattr(
        dbmod, "get_connection", lambda read_only=False: duckdb.connect(str(db)))

    r = dbmod.check_index_integrity(sample=10)

    assert r["ok"] is True
    assert r["total_rows"] == n
    assert r["checked_symbols"] == len(_SYMBOLS)
    assert r["checked_dates"] == len(_DATES)
    assert r["bad_symbols"] == [] and r["bad_dates"] == []
    assert set(r["db_size"]) == {"total_blocks", "used_blocks",
                                 "free_blocks", "free_pct"}
    assert r["checked_at"]


def test_healthy_db_counts_match_and_no_false_positive(tmp_path, monkeypatch):
    """范围查与等值查在健康库上必须逐值相等（哨兵不误报）。"""
    db = tmp_path / "ok3.duckdb"
    _make_db(db)
    monkeypatch.setattr(
        dbmod, "get_connection", lambda read_only=False: duckdb.connect(str(db)))

    r = dbmod.check_index_integrity(sample=1)  # 抽样 1 → 覆盖抽样分支

    assert r["ok"] is True
    assert r["checked_symbols"] == 1 and r["checked_dates"] == 1


# ────────────────────────── 注入不一致（证明哨兵真能抓到） ──────────────────────────

def test_injected_row_loss_is_detected(tmp_path, monkeypatch):
    """等值查丢行 → ok=False，且 bad_symbols / bad_dates 均非空。"""
    db = tmp_path / "bad.duckdb"
    _make_db(db)
    real = duckdb.connect(str(db))
    monkeypatch.setattr(
        dbmod, "get_connection", lambda read_only=False: FaultConn(real))

    r = dbmod.check_index_integrity(sample=10)

    assert r["ok"] is False
    assert r["bad_symbols"], "symbol 列必须能捕捉到丢行（只查 trade_date 会漏判）"
    assert r["bad_dates"], "trade_date 列必须能捕捉到丢行（当初 QA 漏判之处）"
    for b in r["bad_symbols"] + r["bad_dates"]:
        assert b["eq"] == 0 and b["range"] > 0, b
    assert r["checked_symbols"] == len(_SYMBOLS)
    assert r["checked_dates"] == len(_DATES)


def test_sample_distinct_rejects_unknown_column():
    """任何非白名单列名都必须被拒绝（防 SQL 注入）。"""
    with pytest.raises(ValueError):
        dbmod._sample_distinct(None, "close; DROP TABLE daily_kline", 5)


# ────────────────────────── CLI 退出码（真起子进程） ──────────────────────────

def test_cli_exit_code_0_on_healthy_db(tmp_path):
    db = tmp_path / "cli_ok.duckdb"
    _make_db(db)
    p = subprocess.run(
        [sys.executable, str(CLI), "--db", str(db), "--sample", "5", "--json"],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert p.returncode == 0, f"stdout={p.stdout}\nstderr={p.stderr}"
    data = json.loads(p.stdout)
    assert data["ok"] is True
    assert data["total_rows"] == _ROWS


def test_cli_exit_code_2_on_injected_fault(tmp_path):
    """真起子进程 + 注入丢行 → 退出码必须是 2。"""
    db = tmp_path / "cli_bad.duckdb"
    _make_db(db)
    code = f'''
import sys, importlib.util
sys.path.insert(0, r"{_ROOT}")
import duckdb, data.database as dbmod

class _Z:
    def fetchone(self): return (0,)
    def fetchall(self): return []
    def df(self): return None

class _Fault:
    def __init__(self, real): self._real = real
    def execute(self, q, params=()):
        if "symbol = ?" in q or "trade_date = ?" in q:
            return _Z()
        return self._real.execute(q, params) if params else self._real.execute(q)
    def __getattr__(self, name): return getattr(self._real, name)

real = duckdb.connect(r"{db}")
dbmod.get_connection = lambda read_only=False: _Fault(real)

spec = importlib.util.spec_from_file_location("cli", r"{CLI}")
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)
sys.exit(cli.main(["--db", r"{db}", "--sample", "5"]))
'''
    p = subprocess.run([sys.executable, "-c", code],
                       capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    assert p.returncode == 2, f"stdout={p.stdout}\nstderr={p.stderr}"
    assert "不一致" in p.stdout, p.stdout


# ── 自愈逻辑（plan_secondary_rebuild）────────────────────────────────
# 背景：2026-10-20/21/22 连续三次因二级 ART 索引局部损坏，(0.5) 步 hard-fail
# 导致整条同步链跳过。自愈只允许动**二级**索引，主键一律留给人工。


def test_plan_picks_only_matching_secondary_index():
    """mismatch 命中 (t, col) → 只返回覆盖该列的那个二级索引。"""
    from tools.check_db_integrity import plan_secondary_rebuild

    mismatches = [{"table": "fund_flow_daily", "column": "symbol",
                   "value": "000333", "eq": 30, "truth": 31}]
    rows = [
        ("idx_ff_date", "fund_flow_daily",
         "CREATE INDEX idx_ff_date ON fund_flow_daily(trade_date);"),
        ("idx_ff_symbol", "fund_flow_daily",
         "CREATE INDEX idx_ff_symbol ON fund_flow_daily(symbol);"),
        ("idx_other", "other_table",
         "CREATE INDEX idx_other ON other_table(symbol);"),
    ]
    to_rebuild, skipped = plan_secondary_rebuild(mismatches, rows)
    assert [x["name"] for x in to_rebuild] == ["idx_ff_symbol"]
    assert skipped == []
    assert to_rebuild[0]["sql"].startswith("CREATE INDEX")


def test_plan_never_rebuilds_primary():
    """🔴 主键索引即使覆盖了出问题的列，也必须只进 skipped_primary。"""
    from tools.check_db_integrity import plan_secondary_rebuild

    mismatches = [{"table": "daily_kline", "column": "trade_date", "eq": 1, "truth": 2}]
    rows = [("daily_kline_symbol_trade_date_pkey", "daily_kline",
             "CREATE UNIQUE INDEX daily_kline_symbol_trade_date_pkey "
             "ON daily_kline(symbol, trade_date);")]
    to_rebuild, skipped = plan_secondary_rebuild(mismatches, rows)
    assert to_rebuild == []
    assert skipped == ["daily_kline_symbol_trade_date_pkey"]


def test_plan_noop_when_no_mismatch_or_unrelated():
    """无 mismatch / 列不相关 → 不动任何索引（避免无谓的重建风暴）。"""
    from tools.check_db_integrity import plan_secondary_rebuild

    rows = [("idx_ff_symbol", "fund_flow_daily",
             "CREATE INDEX idx_ff_symbol ON fund_flow_daily(symbol);")]
    assert plan_secondary_rebuild([], rows) == ([], [])
    assert plan_secondary_rebuild(
        [{"table": "lhb_daily", "column": "trade_date"}], rows) == ([], [])


def test_rebuild_secondary_indexes_actually_drops_and_recreates(tmp_path):
    """集成：在临时库上真的 DROP + CREATE，且数据仍可查（不能只测纯函数）。"""
    from tools.check_db_integrity import rebuild_secondary_indexes

    db = tmp_path / "t.duckdb"
    con = duckdb.connect(str(db))
    con.execute("CREATE TABLE t (symbol VARCHAR, v INTEGER)")
    con.executemany("INSERT INTO t VALUES (?,?)",
                    [("a", 1), ("a", 2), ("b", 3)])
    con.execute("CREATE INDEX idx_t_symbol ON t(symbol)")
    con.close()

    res = rebuild_secondary_indexes(db, [{"table": "t", "column": "symbol"}])
    assert res["rebuilt"] == ["idx_t_symbol"], res
    assert res["errors"] == []

    con = duckdb.connect(str(db), read_only=True)
    try:
        # 索引存在且等值查仍返回正确行数（重建没把数据弄坏）
        assert con.execute(
            "SELECT count(*) FROM duckdb_indexes() WHERE index_name='idx_t_symbol'"
        ).fetchone()[0] == 1
        assert con.execute("SELECT count(*) FROM t WHERE symbol='a'").fetchone()[0] == 2
    finally:
        con.close()
