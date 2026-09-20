"""数据源一致性哨兵 `tools/check_qfq_source.py` 回归测试。

故障背景：refresh_qfq 曾按 ("sh","sz","bj") 取第一个存在的 .day，把 sh 目录下的
`000xxx`（**上证指数系列**）当成深市个股，指数点位写进 K 线（2026-09-19 事故）。

本文件全部用**临时目录**自建 vipdoc（真 .day 二进制）+ 临时 DuckDB，不碰生产库。
通过真起子进程跑 CLI，验证退出码与检出结果。
"""
import datetime as _dt
import json
import struct
import subprocess
import sys
from pathlib import Path

import duckdb
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import data.database as dbmod  # noqa: E402
import data.tdx_reader as tdxr  # noqa: E402

CLI = _ROOT / "tools" / "check_qfq_source.py"

TDX_DAY_SIZE = 32
_FMT = "<IIIIIfII"


def _rec(date: int, o: float, h: float, l: float, c: float, vol: int = 100) -> bytes:
    """构造一条合法 .day 记录（价格 ×100 存整数）。"""
    return struct.pack(_FMT, date, int(o * 100), int(h * 100),
                       int(l * 100), int(c * 100), 1000.0, vol, 0)


def _write_day(path: Path, records: list[bytes]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(records))
    return path


# 深市个股 000001：3 个交易日，末收 10.5
_STOCK_RECS = [
    _rec(20250101, 10.0, 10.6, 9.9, 10.0),
    _rec(20250102, 10.0, 10.4, 9.8, 10.2),
    _rec(20250103, 10.2, 10.8, 10.1, 10.5),
]
# sh 目录下的「上证指数」000001：末收 6900.72（错源就是取到了这个）
_INDEX_RECS = [
    _rec(20250101, 6900.0, 6950.0, 6880.0, 6900.0),
    _rec(20250102, 6900.0, 6920.0, 6890.0, 6910.0),
    _rec(20250103, 6910.0, 6940.0, 6895.0, 6900.72),
]


def _make_db(path: Path, rows: list[tuple]) -> None:
    """rows: [(symbol, 'YYYY-MM-DD', close), ...]"""
    con = duckdb.connect(str(path))
    try:
        con.execute(
            "CREATE TABLE daily_kline "
            "(symbol VARCHAR, trade_date DATE, close DOUBLE)")
        con.executemany(
            "INSERT INTO daily_kline VALUES (?, ?, ?)",
            [(s, _dt.date.fromisoformat(d), c) for s, d, c in rows])
    finally:
        con.close()


def _run_cli(db: Path, vipdoc: Path, extra: list[str] | None = None):
    cmd = [sys.executable, str(CLI), "--db", str(db), "--vipdoc", str(vipdoc),
           "--json"] + (extra or [])
    return subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")


@pytest.fixture
def vipdoc(tmp_path):
    """同时造 sh000001（指数）与 sz000001（个股）—— 正是事故的诱因场景。"""
    root = tmp_path / "vipdoc"
    _write_day(root / "sh" / "lday" / "sh000001.day", _INDEX_RECS)
    _write_day(root / "sz" / "lday" / "sz000001.day", _STOCK_RECS)
    return root


# ────────────────────────── 干净样本 ──────────────────────────

def test_clean_db_exits_0_and_picks_sz_not_sh(tmp_path, vipdoc):
    """DB 与 sz 个股一致 → exit 0。若错取 sh 指数，本用例会因锚点不符而失败。"""
    db = tmp_path / "clean.duckdb"
    _make_db(db, [("000001", "2025-01-01", 10.0),
                  ("000001", "2025-01-02", 10.2),
                  ("000001", "2025-01-03", 10.5)])

    p = _run_cli(db, vipdoc)

    assert p.returncode == 0, f"stdout={p.stdout}\nstderr={p.stderr}"
    r = json.loads(p.stdout)
    assert r["ok"] is True
    assert r["violations"] == []
    assert r["checked"] == 1


def test_symbol_without_source_is_skipped_not_violation(tmp_path, vipdoc):
    """vipdoc 里没有的代码 → 跳过并计数，不算违规。"""
    db = tmp_path / "nosrc.duckdb"
    _make_db(db, [("600000", "2025-01-01", 8.0),
                  ("600000", "2025-01-02", 8.2)])

    p = _run_cli(db, vipdoc)

    assert p.returncode == 0, p.stdout + p.stderr
    r = json.loads(p.stdout)
    assert r["ok"] is True
    assert r["checked"] == 0
    assert r["skipped_no_source"] == 1


# ────────────────────────── 坏样本必须被检出 ──────────────────────────

def test_anchor_mismatch_detected(tmp_path, vipdoc):
    """不变量 A：DB 锚点 close = 指数点位（错源）→ exit 2，kind=anchor。"""
    db = tmp_path / "bad_anchor.duckdb"
    _make_db(db, [("000001", "2025-01-01", 10.0),
                  ("000001", "2025-01-02", 10.2),
                  ("000001", "2025-01-03", 6900.72)])  # ← 写成上证指数点位

    p = _run_cli(db, vipdoc)

    assert p.returncode == 2, f"stdout={p.stdout}\nstderr={p.stderr}"
    r = json.loads(p.stdout)
    assert r["ok"] is False
    assert len(r["violations"]) == 1
    v = r["violations"][0]
    assert "anchor" in v["kinds"]
    assert v["symbol"] == "000001" and v["market"] == "sz"
    assert v["anchor_date"] == "2025-01-03"
    assert v["src_close"] == pytest.approx(10.5)
    assert v["db_close"] == pytest.approx(6900.72)
    assert v["ratio"] > 100          # 错源特征：100~1000 倍
    assert v["db_rows"] == v["src_rows"] == 3   # 本次只违反 A，不违反 B


def test_row_count_mismatch_detected(tmp_path, vipdoc):
    """不变量 B：DB 行数偏多（多出本源没有的日期）→ exit 2，kind=rows。"""
    db = tmp_path / "bad_rows.duckdb"
    _make_db(db, [("000001", "2024-12-30", 9.8),   # 本源没有
                  ("000001", "2024-12-31", 9.9),   # 本源没有
                  ("000001", "2025-01-01", 10.0),
                  ("000001", "2025-01-02", 10.2),
                  ("000001", "2025-01-03", 10.5)])

    p = _run_cli(db, vipdoc)

    assert p.returncode == 2, f"stdout={p.stdout}\nstderr={p.stderr}"
    r = json.loads(p.stdout)
    assert r["ok"] is False
    v = r["violations"][0]
    assert "rows" in v["kinds"]
    assert "anchor" not in v["kinds"]        # 锚点仍相等，隔离出 B
    assert v["db_rows"] == 5 and v["src_rows"] == 3


# ────────────────────────── 市场解析单元测试（根因） ──────────────────────────

def test_resolve_day_file_prefers_correct_market(vipdoc):
    """000001 必须解析到 sz（个股），绝不能取到 sh 的上证指数。"""
    resolved = tdxr.resolve_day_file(vipdoc, "000001")
    assert resolved is not None
    market, path = resolved
    assert market == "sz"
    assert path.name == "sz000001.day"


def test_resolve_day_file_zfills_short_symbol(vipdoc):
    """'1' 这种短代码也要 zfill(6) 后再匹配。"""
    resolved = tdxr.resolve_day_file(vipdoc, "1")
    assert resolved is not None and resolved[0] == "sz"


def test_is_target_stock_rejects_sh_index_codes():
    """sh 目录下的 000xxx 是上证指数，不是个股。"""
    assert dbmod.is_target_stock("000001", "sh") is False
    assert dbmod.is_target_stock("000001", "sz") is True
    assert dbmod.is_target_stock("000681", "sh") is False
    assert dbmod.is_target_stock("000681", "sz") is True
