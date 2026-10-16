"""守卫：全库 ART 索引一致性只读探针（M13-A：覆盖所有带索引的表/列，退出码 4）。

背景
----
原探针只对照 `daily_kline.symbol` 一处；实测损坏是**按 key 局部**的
（同一索引 `lhb_daily.trade_date='2026-09-30'` 丢行、`'2026-10-09'` 正常），
且只枚举 `duckdb_indexes()` 会漏掉**全部主键 ART**（主键不出现在该目录表里）。
本文件把 `tools/check_db_integrity.py` 的泛化结果钉死：

  * `list_index_targets` 必须**同时**枚举次要索引与主键，并跳过 0 行表；
  * `probe_all_indexes` 必须对每个 (table, column) 单元做「等值查 vs 全扫真值」
    对照，逐 key 采样；
  * `compare_value_counts` 纯判定：一致 → 无 mismatch；少行 / 多行 → 都报。

**证伪力**（把被测逻辑改坏必须变红）：
  * 去掉 `list_index_targets` 里的主键枚举分支 →
    `test_list_index_targets_enumerates_secondary_and_primary_skips_empty`
    变红；
  * 把真值基准换成「同受 pushdown 影响的 `trim(col)=?`」或删掉对照 →
    `test_probe_all_detects_secondary_index_rowloss` 变红；
  * 把 `compare_value_counts` 恒返回 `[]` →
    `test_pure_fewer_rows_detected` / `test_pure_more_rows_detected` 变红。

不碰生产库：纯函数用例喂数字；端到端用例全部用 `tmp_path` 自建合成库；
CLI 用例 monkeypatch 掉 `check_index_integrity`，绝不读
`data_cache/stock_system.duckdb`。
"""
import importlib.util
import json
import sys
from pathlib import Path

import duckdb

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import data.database as dbmod  # noqa: E402

CLI_PATH = _ROOT / "tools" / "check_db_integrity.py"


def _load_cli():
    """按文件路径加载 CLI 模块（tools/ 不是包，无法直接 import）。"""
    spec = importlib.util.spec_from_file_location(
        "check_db_integrity_cli_idx", CLI_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_CLI = _load_cli()
compare_value_counts = _CLI.compare_value_counts
list_index_targets = _CLI.list_index_targets
probe_all_indexes = _CLI.probe_all_indexes


def _build_db(path) -> None:
    """合成库：t_main（主键 a + 次要索引 b）有行；t_empty（主键 + 索引）0 行。"""
    con = duckdb.connect(str(path))
    try:
        con.execute(
            "CREATE TABLE t_main (a INTEGER, b INTEGER, c VARCHAR, "
            "PRIMARY KEY(a))")
        con.execute("CREATE INDEX idx_b ON t_main(b)")
        con.execute(
            "CREATE TABLE t_empty (a INTEGER, b INTEGER, PRIMARY KEY(a))")
        con.execute("CREATE INDEX idx_empty_b ON t_empty(b)")
        con.executemany(
            "INSERT INTO t_main VALUES (?, ?, ?)",
            [(i, i % 3, f"c{i}") for i in range(9)])
    finally:
        con.close()


# ─────────────────────── 纯函数：compare_value_counts ───────────────────────

def test_pure_consistent_no_mismatch():
    """一致（eq == truth）→ 无 mismatch。"""
    assert compare_value_counts(
        [{"table": "t", "column": "c", "value": "x", "eq": 3, "truth": 3}]) == []


def test_pure_fewer_rows_detected():
    """少行（eq < truth）→ 报 mismatch，且 table/column 定位正确。"""
    m = compare_value_counts(
        [{"table": "lhb_daily", "column": "trade_date",
          "value": "2026-09-30", "eq": 0, "truth": 66}])

    assert len(m) == 1, m
    assert m[0]["table"] == "lhb_daily" and m[0]["column"] == "trade_date"
    assert m[0]["eq"] == 0 and m[0]["truth"] == 66


def test_pure_more_rows_detected():
    """多行（eq > truth）→ 同样报 mismatch（不放过任何不等）。"""
    m = compare_value_counts(
        [{"table": "t", "column": "c", "value": "x", "eq": 5, "truth": 2}])

    assert len(m) == 1, m
    assert m[0]["eq"] == 5 and m[0]["truth"] == 2


def test_pure_mixed_matrix():
    """混合矩阵：只挑出不一致项，一致项保持原样剔除。"""
    m = compare_value_counts([
        {"table": "t", "column": "a", "value": 1, "eq": 2, "truth": 2},
        {"table": "t", "column": "a", "value": 2, "eq": 0, "truth": 4},
        {"table": "u", "column": "b", "value": 3, "eq": 7, "truth": 1},
    ])

    assert {(x["table"], x["column"], x["value"]) for x in m} == {
        ("t", "a", 2), ("u", "b", 3)}


# ─────────────────── list_index_targets：次要索引 + 主键 + 跳过空表 ───────────────────

def test_list_index_targets_enumerates_secondary_and_primary_skips_empty(tmp_path):
    """承重断言：主键（constraints）与次要索引（indexes）都枚举到，空表跳过。"""
    db = tmp_path / "targets.duckdb"
    _build_db(db)

    conn = duckdb.connect(str(db), read_only=True)
    try:
        targets = list_index_targets(conn)
    finally:
        conn.close()

    by_key = {(t["kind"], t["table"], t["name"]): t["columns"] for t in targets}

    # 主键 ART 必须被枚举到（只查 duckdb_indexes() 会漏掉它 → 本条变红）
    assert ("primary", "t_main", "t_main_a_pkey") in by_key, by_key
    assert by_key[("primary", "t_main", "t_main_a_pkey")] == ["a"]
    # 次要索引必须被枚举到
    assert ("secondary", "t_main", "idx_b") in by_key, by_key
    assert by_key[("secondary", "t_main", "idx_b")] == ["b"]

    # 0 行表（t_empty）的主键与次要索引都必须被跳过
    assert all(t["table"] != "t_empty" for t in targets), targets

    # 确定性排序：按 (table, kind, name)
    assert targets == sorted(
        targets, key=lambda t: (t["table"], t["kind"], t["name"]))


# ─────────────────── probe_all_indexes：健康 / 注入丢行 ───────────────────

def test_probe_all_healthy_ok_and_checked(tmp_path):
    """合成健康库：ok=True、有值被对照、不变量 checked+skipped==targets。"""
    db = tmp_path / "healthy.duckdb"
    _build_db(db)

    conn = duckdb.connect(str(db), read_only=True)
    try:
        r = probe_all_indexes(conn, sample_size=10)
    finally:
        conn.close()

    assert r["ok"] is True, r
    assert r["mismatches"] == [], r
    assert r["checked_values"] > 0, r
    assert r["checked_targets"] >= 1, r
    assert r["checked_targets"] + len(r["skipped"]) == len(r["targets"]), r
    assert {t["column"] for t in r["targets"]} >= {"a", "b"}, r["targets"]


class _ZeroRel:
    """伪造「等值查命中 0 行」的结果对象。"""

    def fetchone(self):
        return (0,)

    def fetchall(self):
        return []

    def df(self):
        return None


class _LossConn:
    """包装真连接，仅把对列 ``b`` 的等值查伪造为 0 行（模拟次要索引丢行）。

    真值基准（``GROUP BY``）与列 ``a``（主键）照常走真连接。
    """

    def __init__(self, real):
        self._real = real

    def execute(self, query, params=()):
        if 'WHERE "b" = ?' in query:
            return _ZeroRel()
        return self._real.execute(query, params) if params else self._real.execute(query)

    def __getattr__(self, name):
        return getattr(self._real, name)


def test_probe_all_detects_secondary_index_rowloss(tmp_path):
    """承重断言：次要索引列 ``b`` 等值查丢行 → ok=False，且定位到 t_main.b。

    证伪力：若去掉「等值查 vs 真值」对照（或把真值也算错），本条变红。
    """
    db = tmp_path / "loss.duckdb"
    _build_db(db)
    real = duckdb.connect(str(db), read_only=True)
    try:
        r = probe_all_indexes(_LossConn(real), sample_size=10)
    finally:
        real.close()

    assert r["ok"] is False, r
    cols = {(m["table"], m["column"]) for m in r["mismatches"]}
    assert ("t_main", "b") in cols, r["mismatches"]
    # 只坏 b（次要索引列）；a（主键列）不受影响 → 证明是列级定位而非整体误报
    assert ("t_main", "a") not in cols, r["mismatches"]
    for m in r["mismatches"]:
        assert m["eq"] < m["truth"], m


# ─────────────────────── CLI 接线（monkeypatch，不碰生产库） ───────────────────────

def _patch_healthy_integrity(monkeypatch) -> None:
    """把 ``check_index_integrity`` 换成「等值查一致、无死块」的桩。"""
    monkeypatch.setattr(dbmod, "check_index_integrity",
                        lambda sample=200: {
                            "ok": True,
                            "db_size": {"total_blocks": 1, "used_blocks": 1,
                                        "free_blocks": 0, "free_pct": 5.0},
                            "total_rows": 9, "bad_symbols": [], "bad_dates": [],
                            "checked_symbols": 0, "checked_dates": 0,
                            "checked_at": "x"})


def test_cli_json_includes_index_probe(tmp_path, monkeypatch, capsys):
    """``--json`` 输出新增 ``index_probe`` 键；健康库 → rc 0。"""
    db = tmp_path / "cli.duckdb"
    _build_db(db)
    _patch_healthy_integrity(monkeypatch)
    monkeypatch.setattr(dbmod, "DB_PATH", dbmod.DB_PATH)

    rc = _CLI.main(["--db", str(db), "--json", "--no-pk-probe"])

    out = capsys.readouterr().out
    assert rc == 0, out
    data = json.loads(out)  # stdout 必须只有合法 JSON
    assert "index_probe" in data
    assert data["index_probe"]["ok"] is True
    assert data["index_probe"]["checked_targets"] >= 1
