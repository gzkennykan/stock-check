"""M13-B 守卫：DuckDB 索引**写侧**探针（``tools/index_write_probe.py``）。

背景
----
``lhb_daily`` 的次要索引 ``idx_lhb_date`` 存在**读侧完全看不见**的局部损坏：在库副本上
执行幂等 ``UPDATE ... WHERE trade_date = '2026-09-30'`` 会在 ``COMMIT`` 抛
``Failed to delete all rows from index. Only deleted 0 out of 66 rows.``，而换 key
``'2026-10-09'`` 则正常 —— 只有「真的去写这个索引」才能暴露它。详见模块 docstring。

本文件覆盖什么
--------------
* 纯函数 ``classify_write_probe`` 的判定矩阵（全 OK / 含 FATAL / 空输入）；
* **安全护栏**：副本路径 == 源库路径 → ``ValueError``；
* **非破坏性**：健康临时库上跑探针 → ``ok=True``、源库行数 / 大小 / mtime **不变**、
  副本被清理；``keep_copy=True`` 时副本保留；
* **降级**：``db_path`` 不存在 ⇒ ``ok=None`` 且 ``error`` 非空、**不抛异常**；
* 🔴 **绝不 DELETE**：断言生成 SQL 的纯函数输出、worker 源码、以及**真正传给子进程的
  SQL 文本**里都不含 ``DELETE``；并断言子进程拿到的永远是**副本**路径；
* 采样**确定性**：同输入两次得到同一 key 列表（且可推导：等于 4 个日期的升序）；
* 0 行表被跳过；无目标时降级为 ``ok=None``；
* CLI：``--json`` 输出合法 JSON、退出码 0 / 1 / 2。

不碰生产库
----------
全部用例用 ``tmp_path`` 造合成小库；副本目录也在 ``tmp_path`` 下自动清理。
绝不在 ``data_cache/stock_system.duckdb`` 上做任何读写。
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import duckdb
import pytest

_ROOT = Path(__file__).resolve().parent.parent
MODULE_PATH = _ROOT / "tools" / "index_write_probe.py"


def _load_module():
    """按文件路径加载 tools 模块（``tools/`` 不是包，无法直接 import）。"""
    spec = importlib.util.spec_from_file_location("index_write_probe_under_test",
                                                  MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


probe = _load_module()
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


# ─────────────────────────── 合成库 / 用例夹具 ───────────────────────────

_N_DATES = 4


def _build_db(path: Path) -> None:
    """建一个带两个次要索引 + 一个 0 行表索引的小合成库。"""
    conn = duckdb.connect(str(path))
    try:
        conn.execute(
            "CREATE TABLE lhb_daily ("
            "  symbol VARCHAR(10) NOT NULL,"
            "  trade_date DATE NOT NULL,"
            "  close DOUBLE,"
            "  PRIMARY KEY (symbol, trade_date))")
        conn.execute("CREATE INDEX idx_lhb_date ON lhb_daily(trade_date)")
        conn.execute(
            "CREATE TABLE zt_pool_daily ("
            "  symbol VARCHAR(10) NOT NULL,"
            "  trade_date DATE NOT NULL,"
            "  close DOUBLE,"
            "  PRIMARY KEY (symbol, trade_date))")
        conn.execute("CREATE INDEX idx_zt_date ON zt_pool_daily(trade_date)")
        # 0 行表 + 索引 → 必须被 skipped（不产生子进程）。
        conn.execute("CREATE TABLE empty_tbl (k VARCHAR)")
        conn.execute("CREATE INDEX idx_empty ON empty_tbl(k)")

        rows = []
        for d in range(1, _N_DATES + 1):
            day = f"2026-09-{d:02d}"
            for i in range(3):
                rows.append((f"{i:06d}", day, float(i)))
        conn.executemany("INSERT INTO lhb_daily VALUES (?, ?, ?)", rows)
        conn.executemany("INSERT INTO zt_pool_daily VALUES (?, ?, ?)", rows[:1])
    finally:
        conn.close()


def _row_count(db_path: Path, table: str) -> int:
    conn = duckdb.connect(str(db_path), read_only=True)
    try:
        return int(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
    finally:
        conn.close()


# ─────────────────────── 1. 纯函数：classify_write_probe ───────────────────────

def test_classify_all_ok():
    """全 COMMIT_OK → ok=True、clean 齐全、corrupt 为空。"""
    res = [
        {"table": "a", "column": "c", "key": "1", "result": "COMMIT_OK"},
        {"table": "b", "column": "d", "key": "2", "result": "COMMIT_OK"},
    ]
    r = probe.classify_write_probe(res)
    assert r["ok"] is True, r
    assert r["corrupt"] == []
    assert len(r["clean"]) == 2
    assert r["clean"][0]["result"] == "COMMIT_OK"
    assert r["clean"][0]["table"] == "a"


def test_classify_fatal_marks_corrupt_with_identity():
    """含一条 FATAL → ok=False，且 corrupt 指明 table/column/key 与原错误。"""
    res = [
        {"table": "lhb_daily", "column": "trade_date", "key": "2026-09-30",
         "result": "FATAL:FATAL Error: Failed to delete all rows from index."},
        {"table": "lhb_daily", "column": "trade_date", "key": "2026-10-09",
         "result": "COMMIT_OK"},
    ]
    r = probe.classify_write_probe(res)
    assert r["ok"] is False, r
    assert len(r["corrupt"]) == 1
    c = r["corrupt"][0]
    assert c["table"] == "lhb_daily"
    assert c["column"] == "trade_date"
    assert c["key"] == "2026-09-30"
    assert "Failed to delete all rows from index" in c["error"]
    assert len(r["clean"]) == 1
    assert r["clean"][0]["key"] == "2026-10-09"


def test_classify_empty_input_is_ok():
    """空输入 → ok=True、corrupt / clean 均为空。"""
    r = probe.classify_write_probe([])
    assert r["ok"] is True, r
    assert r["corrupt"] == []
    assert r["clean"] == []


def test_classify_indeterminate_entries_ignored():
    """超时 / 子进程异常（非定论）不计入 corrupt，也不翻转 ok。"""
    res = [{"table": "a", "column": "c", "key": "1", "result": "TIMEOUT:超过 300s"}]
    r = probe.classify_write_probe(res)
    assert r["ok"] is True, r
    assert r["corrupt"] == []
    assert r["clean"] == []


# ─────────────────────── 2. 安全护栏 ───────────────────────

def test_guard_copy_path_equal_to_source_raises(tmp_path):
    """副本路径 == 源库路径 → 立刻 ValueError（绝不在源库上做写操作）。"""
    db = tmp_path / "x.duckdb"
    db.write_bytes(b"")  # 存在即可，护栏只看路径

    with pytest.raises(ValueError):
        probe.resolve_copy_path(db, workdir=tmp_path, copy_name="x.duckdb")

    # 同样的库、换个副本名 → 正常返回，且不等于源库。
    dst = probe.resolve_copy_path(db, workdir=tmp_path, copy_name="copy.duckdb")
    assert dst != db.resolve()
    assert dst.name == "copy.duckdb"


def test_guard_copy_name_must_be_bare_filename(tmp_path):
    """copy_name 含路径分隔符 → ValueError（防止把副本写到别处）。"""
    db = tmp_path / "x.duckdb"
    with pytest.raises(ValueError):
        probe.resolve_copy_path(db, workdir=tmp_path, copy_name="sub/x.duckdb")


def _ext(path) -> str:
    """Windows **扩展长度路径**写法（``\\?\\`` 前缀）。

    ``pathlib.Path.resolve()`` 会**保留**该前缀（实测），因此同一文件会出现「带前缀」
    与「不带前缀」两种字符串形式 —— 这是 M13-B2 缺陷 1 的根因。
    """
    return "\\\\?\\" + str(path)


def test_guard_extended_length_db_path_raises(tmp_path):
    """🔴 承重：``\\?\\`` 前缀的 ``db_path`` 必须仍被判为「与源库同一文件」→ ValueError。

    修前：``Path("\\\\?\\D:\\…\\A.duckdb").resolve()`` 保留前缀 ⇒ 与归一化的 ``dst``
    字符串不等 ⇒ 护栏放行（实测 str_eq=False / samefile=True）。
    """
    db = tmp_path / "A.duckdb"
    _build_db(db)

    # 先证明这确实是「同一文件」而不是字符串相等（否则用例失去意义）
    assert probe._normalize_path(_ext(db)) == probe._normalize_path(db)

    with pytest.raises(ValueError):
        probe.resolve_copy_path(_ext(db), workdir=tmp_path, copy_name="A.duckdb")


def test_guard_extended_length_workdir_raises(tmp_path):
    """🔴 承重：``workdir`` 带 ``\\?\\`` 前缀时也必须被拦住（同一文件的另一种写法）。"""
    db = tmp_path / "A.duckdb"
    _build_db(db)

    with pytest.raises(ValueError):
        probe.resolve_copy_path(db, workdir=_ext(tmp_path), copy_name="A.duckdb")


@pytest.mark.parametrize("bad", ["", ".", "..", "a/b", "a\\b", "../x.duckdb", "C:x.duckdb"])
def test_guard_rejects_non_filename_copy_name(tmp_path, bad):
    """``copy_name`` 必须是纯文件名：空 / ``.`` / ``..`` / 含分隔符或 ``:`` 一律拒绝。

    （``Path("..").name == ".."`` 会让旧校验 ``Path(copy_name).name != copy_name`` 失效。）
    """
    db = tmp_path / "A.duckdb"
    with pytest.raises(ValueError):
        probe.resolve_copy_path(db, workdir=tmp_path / "wd", copy_name=bad)


def test_extended_length_path_never_deletes_source(tmp_path):
    """🔴 承重（缺陷 1 的后果）：``\\?\\`` 前缀调用端到端探针 ⇒ 抛 ValueError 且**源库仍在**。

    修前实测：护栏放行 → ``copy2`` 抛 WinError 32 → 被吞成 ``ok=None`` → ``finally``
    把 ``dst``（=源库实路径）``unlink`` ⇒ **源库被删除**。
    """
    db = tmp_path / "A.duckdb"
    _build_db(db)
    before = db.stat()

    with pytest.raises(ValueError):
        probe.probe_index_write_path(_ext(db), workdir=str(tmp_path),
                                     copy_name="A.duckdb", sample_size=1)

    assert db.exists(), "🔴 源库被删除！"
    after = db.stat()
    assert after.st_size == before.st_size
    assert after.st_mtime_ns == before.st_mtime_ns


def test_failed_copy_does_not_delete_target_and_keeps_source(tmp_path, monkeypatch):
    """🔴 承重（纵深防御）：``copy2`` 失败 ⇒ ``ok=None``，且**只删自己创建的副本**。

    场景：副本目标位置已存在一个**别人的**文件，此时 ``copy2`` 因文件被占用而失败。
    若 ``finally`` 无条件 ``_remove_copy(dst)``，就会把这个无关文件删掉；
    有 ``created`` 标志时它必须原样保留，源库也必须原样保留。
    """
    db = tmp_path / "src.duckdb"
    _build_db(db)
    workdir = tmp_path / "wd"
    workdir.mkdir()
    victim = workdir / "idxprobe_copy.duckdb"   # 已存在的「别人的」文件
    victim.write_bytes(b"preexisting-content")
    before = db.stat()

    def _boom(*_a, **_k):
        raise PermissionError(32, "另一个程序正在使用此文件，进程无法访问。")

    monkeypatch.setattr(probe.shutil, "copy2", _boom)

    r = probe.probe_index_write_path(db, workdir=str(workdir), sample_size=1)

    assert r["ok"] is None, r
    assert r["error"], r
    assert victim.exists(), "🔴 删掉了不是自己创建的文件！"
    assert victim.read_bytes() == b"preexisting-content"
    assert db.exists(), "🔴 源库被删除！"
    after = db.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)


def test_guard_probe_raises_on_equal_copy_path(tmp_path):
    """端到端：把 copy_name 设成源库文件名 → probe_index_write_path 抛 ValueError。"""
    db = tmp_path / "syn.duckdb"
    _build_db(db)
    with pytest.raises(ValueError):
        probe.probe_index_write_path(db, workdir=tmp_path, copy_name="syn.duckdb")


# ─────────────────────── 3. 非破坏性 / 清理 ───────────────────────

def test_probe_non_destructive_and_cleans_copy(tmp_path):
    """健康临时库：ok=True、源库行数/大小/mtime 不变、副本已清理。"""
    db = tmp_path / "syn.duckdb"
    _build_db(db)
    rows_before = _row_count(db, "lhb_daily")
    stat_before = db.stat()
    workdir = tmp_path / "wd"

    r = probe.probe_index_write_path(db, sample_size=2, workdir=workdir)

    assert r["ok"] is True, r
    assert r["corrupt"] == []
    assert len(r["clean"]) > 0, "至少应有 COMMIT_OK 用例"
    assert r["error"] is None
    assert r["copy_path"] is None, "keep_copy=False 时不应留下副本路径"

    stat_after = db.stat()
    assert stat_after.st_size == stat_before.st_size, "源库大小被改动！"
    assert stat_after.st_mtime_ns == stat_before.st_mtime_ns, "源库 mtime 被改动！"
    assert _row_count(db, "lhb_daily") == rows_before

    assert not (workdir / "idxprobe_copy.duckdb").exists(), "副本未被清理"


def test_probe_keep_copy_keeps_file(tmp_path):
    """keep_copy=True → 副本保留且路径回传。"""
    db = tmp_path / "syn.duckdb"
    _build_db(db)
    workdir = tmp_path / "wd_keep"

    r = probe.probe_index_write_path(db, sample_size=1, workdir=workdir, keep_copy=True)

    assert r["ok"] is True, r
    assert r["copy_path"], r
    kept = Path(r["copy_path"])
    assert kept.name == "idxprobe_copy.duckdb"
    assert kept.exists(), "keep_copy=True 但副本不存在"
    assert kept.resolve() != db.resolve()


def test_probe_skips_empty_table(tmp_path):
    """0 行表上的索引必须被 skipped（不产生子进程）。"""
    db = tmp_path / "syn.duckdb"
    _build_db(db)
    r = probe.probe_index_write_path(db, sample_size=2, workdir=tmp_path / "wd_skip")

    reasons = {(s["table"], s["column"]): s["reason"] for s in r["skipped"]}
    assert ("empty_tbl", "k") in reasons, r
    assert "0 行" in reasons[("empty_tbl", "k")]
    assert r["ok"] is True, r


def test_probe_default_workdir_same_drive_as_source(tmp_path):
    """默认副本目录与源库同盘（``<源库目录>/_idxprobe``），且跑完即删。"""
    db = tmp_path / "syn.duckdb"
    _build_db(db)
    r = probe.probe_index_write_path(db, sample_size=1)
    assert r["ok"] is True, r
    default_dir = tmp_path / "_idxprobe"
    assert not default_dir.exists() or not any(default_dir.iterdir()), \
        "默认 _idxprobe 目录应被清理为空/删除"


# ─────────────────────── 4. 降级（不抛异常） ───────────────────────

def test_probe_missing_db_degrades_to_none(tmp_path):
    """db_path 不存在 ⇒ ok=None、error 非空、不抛异常。"""
    missing = tmp_path / "does_not_exist.duckdb"
    r = probe.probe_index_write_path(missing)
    assert r["ok"] is None, r
    assert r["error"], "error 必须给出原因"
    assert r["corrupt"] == []
    assert r["clean"] == []
    assert "不存在" in r["error"]


def test_probe_empty_file_degrades_to_none(tmp_path):
    """空文件（0 字节）⇒ ok=None，不抛异常。"""
    empty = tmp_path / "empty.duckdb"
    empty.write_bytes(b"")
    r = probe.probe_index_write_path(empty, workdir=tmp_path / "wd_empty")
    assert r["ok"] is None, r
    assert r["error"]


def test_probe_no_targets_degrades_to_none(tmp_path):
    """库里没有任何次要索引（且默认不纳入主键）⇒ ok=None、error 说明。"""
    db = tmp_path / "plain.duckdb"
    conn = duckdb.connect(str(db))
    try:
        conn.execute("CREATE TABLE t (a INTEGER)")
        conn.execute("INSERT INTO t VALUES (1)")
    finally:
        conn.close()

    r = probe.probe_index_write_path(db, workdir=tmp_path / "wd_none")
    assert r["ok"] is None, r
    assert r["error"], r


# ─────────────────────── 5. 绝不 DELETE（承重） ───────────────────────

def test_probe_statements_never_delete_and_end_with_commit():
    """生成 SQL 的纯函数：只含 UPDATE、以 COMMIT 收尾、不含 DELETE。"""
    stmts = probe.build_probe_statements("lhb_daily", "trade_date")
    text = (" ".join(stmts["setup"]) + " " + stmts["update"] + " "
            + stmts["commit"]).upper()

    assert "DELETE" not in text, stmts
    assert "UPDATE" in text, stmts
    assert stmts["commit"].strip().upper() == "COMMIT", (
        "收尾必须是 COMMIT —— 换成 ROLLBACK 会漏检该 FATAL（GT 已确认）")
    assert stmts["setup"][-1].strip().upper() == "BEGIN"
    assert "disabled_optimizers" in stmts["setup"][0]
    assert stmts["update"].count("?") == 1, "UPDATE 只应有 1 个参数占位符"


def test_worker_source_never_delete():
    """子进程 worker 源码里不得出现 DELETE / DROP / INSERT。"""
    src = probe._WORKER_SOURCE.upper()
    assert "DELETE" not in src
    assert "DROP" not in src
    assert "INSERT" not in src


def test_run_case_in_subprocess_real_commit_ok(tmp_path):
    """真实子进程 + 真实 DuckDB：健康库上的幂等 UPDATE 必须 ``COMMIT_OK``。

    这是「子进程 ↔ DuckDB 写路径确实被跑通」的端到端证据（不依赖任何 monkeypatch）。
    """
    db = tmp_path / "syn.duckdb"
    _build_db(db)
    stmts = probe.build_probe_statements("lhb_daily", "trade_date")

    res = probe.run_case_in_subprocess(db, stmts, "2026-09-02", 60)

    assert res == probe._MARK_OK, res


def test_run_case_in_subprocess_real_error_is_not_fatal(tmp_path):
    """真实**非致命**错误（表不存在）→ ``ERROR:``，绝不是 ``FATAL:``。

    判别性：证明「只有 DuckDB ``FatalException`` 才算损坏」确实生效，
    Binder / Catalog 类错误不会被误报成索引损坏。
    """
    db = tmp_path / "syn.duckdb"
    _build_db(db)
    stmts = probe.build_probe_statements("no_such_table", "col")

    res = probe.run_case_in_subprocess(db, stmts, "x", 60)

    assert res.startswith(probe._MARK_ERROR), res
    assert not res.startswith(probe._MARK_FATAL), res


def test_probe_bad_explicit_column_is_not_false_positive(tmp_path):
    """显式目标给了不存在的列 → 该目标被 skipped，探针 ``ok=None``（**不误报损坏**）。"""
    db = tmp_path / "syn.duckdb"
    _build_db(db)

    r = probe.probe_index_write_path(
        db, targets=[{"table": "lhb_daily", "column": "no_such_col", "name": "x"}],
        sample_size=1, workdir=tmp_path / "wd_badcol")

    assert r["ok"] is None, r
    assert r["corrupt"] == [], r
    assert any(s["table"] == "lhb_daily" and s["column"] == "no_such_col"
               for s in r["skipped"]), r


def test_probe_passes_no_delete_sql_and_only_copy_to_subprocess(tmp_path, monkeypatch):
    """🔴 承重：记录**真正传给子进程**的库路径与 SQL 文本。

    * SQL 文本绝不含 ``DELETE``；
    * 子进程拿到的永远是**副本**路径（绝不是源库）—— 这是「绝不对源库写」的最终防线。
    """
    db = tmp_path / "syn.duckdb"
    _build_db(db)
    seen_sql: list[dict] = []
    seen_db: list[Path] = []

    def _recorder(dst, statements, key, timeout):
        seen_db.append(Path(dst))
        seen_sql.append(statements)
        return probe._MARK_OK

    monkeypatch.setattr(probe, "run_case_in_subprocess", _recorder)
    r = probe.probe_index_write_path(db, sample_size=2, workdir=tmp_path / "wd_rec")

    assert r["ok"] is True, r
    assert seen_sql, "没有任何用例被送进子进程"
    assert seen_db, "没有记录到子进程库路径"

    for s in seen_sql:
        text = (" ".join(s["setup"]) + " " + s["update"] + " " + s["commit"]).upper()
        assert "DELETE" not in text, s
    for p in seen_db:
        assert p.resolve() != db.resolve(), "子进程被喂了**源库**路径！"
        assert p.name == "idxprobe_copy.duckdb", p


# ─────────────────────── 6. 注入 FATAL → 必须检出（承重） ───────────────────────

def test_probe_detects_injected_fatal(tmp_path, monkeypatch):
    """把子进程结果伪造成 FATAL → 探针必须报 ok=False 并点名 table/column/key。

    （合成库里造不出真坏索引，故用注入的 runner 验证「聚合判定」确实承重。）
    """
    db = tmp_path / "syn.duckdb"
    _build_db(db)
    calls = {"n": 0}

    def _fake(dst, statements, key, timeout):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("FATAL:FATAL Error: Invalid Input Error: Failed to delete all "
                    "rows from index. Only deleted 0 out of 3 rows.")
        return probe._MARK_OK

    monkeypatch.setattr(probe, "run_case_in_subprocess", _fake)
    r = probe.probe_index_write_path(db, sample_size=2, workdir=tmp_path / "wd_fatal")

    assert calls["n"] > 1, "只跑了一个用例，无法验证聚合"
    assert r["ok"] is False, r
    assert len(r["corrupt"]) == 1, r
    c = r["corrupt"][0]
    assert c["table"] in ("lhb_daily", "zt_pool_daily")
    assert c["column"] == "trade_date"
    assert c["key"], "corrupt 必须点名 key"
    assert "Failed to delete all rows from index" in c["error"]
    assert len(r["clean"]) == calls["n"] - 1


def test_probe_indeterminate_cases_go_to_skipped(tmp_path, monkeypatch):
    """子进程超时 / 异常 → 计入 skipped（不误报为损坏）。"""
    db = tmp_path / "syn.duckdb"
    _build_db(db)
    monkeypatch.setattr(probe, "run_case_in_subprocess",
                        lambda dst, s, k, t: "TIMEOUT:超过 300s 未返回")
    r = probe.probe_index_write_path(db, sample_size=1, workdir=tmp_path / "wd_to")

    assert r["ok"] is None, r
    assert any("TIMEOUT" in s["reason"] for s in r["skipped"]), r


# ─────────────────────── 7. 采样确定性 ───────────────────────

def test_sample_keys_deterministic_and_ordered(tmp_path):
    """同输入两次得到同一 key 列表；且 4 个日期的升序（确定性可推导）。"""
    db = tmp_path / "syn.duckdb"
    _build_db(db)
    conn = duckdb.connect(str(db), read_only=True)
    try:
        a = probe.sample_keys(conn, "lhb_daily", "trade_date", 2)
        b = probe.sample_keys(conn, "lhb_daily", "trade_date", 2)
    finally:
        conn.close()

    assert a == b, "采样不确定（两次结果不同）"
    assert a, "采样不得为空"
    assert all(isinstance(k, str) for k in a), a
    assert a == ["2026-09-01", "2026-09-02", "2026-09-03", "2026-09-04"], a
    assert a[0] == "2026-09-01" and a[-1] == "2026-09-04"


def test_enumerate_targets_can_include_primary_keys(tmp_path):
    """显式要求时可顺带枚举主键（``constraint_column_names`` 取首列）。"""
    db = tmp_path / "syn.duckdb"
    _build_db(db)
    conn = duckdb.connect(str(db), read_only=True)
    try:
        auto, _ = probe.enumerate_targets(conn)
        with_pk, _ = probe.enumerate_targets(conn, include_primary_keys=True)
    finally:
        conn.close()

    assert auto and all(t["kind"] == "index" for t in auto)
    kinds = {t["kind"] for t in with_pk}
    assert "primary_key" in kinds, with_pk
    assert any(t["table"] == "lhb_daily" and t["column"] == "symbol"
               for t in with_pk if t["kind"] == "primary_key")


def test_probe_accepts_explicit_primary_key_target(tmp_path, monkeypatch):
    """显式传 targets（主键列）也能正常跑。"""
    db = tmp_path / "syn.duckdb"
    _build_db(db)
    targets = [{"table": "lhb_daily", "column": "symbol",
                "name": "lhb_daily_symbol_trade_date_pkey", "kind": "primary_key"}]
    monkeypatch.setattr(probe, "run_case_in_subprocess",
                        lambda dst, s, k, t: probe._MARK_OK)
    r = probe.probe_index_write_path(db, targets=targets, sample_size=2,
                                     workdir=tmp_path / "wd_pk")
    assert r["ok"] is True, r
    assert r["clean"], r
    assert all(c["column"] == "symbol" for c in r["clean"])


# ─────────────────────── 8. CLI 退出码 / JSON ───────────────────────

def test_cli_healthy_exit_0_and_valid_json(tmp_path, capsys):
    """健康库：退出码 0，``--json`` 的 stdout 是合法 JSON。"""
    db = tmp_path / "syn.duckdb"
    _build_db(db)

    rc = probe.main(["--db", str(db), "--sample", "1", "--json",
                     "--workdir", str(tmp_path / "wd_cli")])
    out = capsys.readouterr().out
    data = json.loads(out)          # 非合法 JSON 会在这里炸

    assert rc == 0, out
    assert data["ok"] is True
    assert "skipped" in data and "copy_path" in data and "elapsed_s" in data


def test_cli_missing_db_exit_2_and_valid_json(tmp_path, capsys):
    """库不存在：退出码 2，``--json`` 仍是合法 JSON。"""
    rc = probe.main(["--db", str(tmp_path / "missing.duckdb"), "--json"])
    data = json.loads(capsys.readouterr().out)

    assert rc == 2
    assert data["ok"] is None
    assert data["error"]


def test_cli_corrupt_exit_1(tmp_path, capsys, monkeypatch):
    """注入 FATAL：退出码 1，``corrupt`` 非空。"""
    db = tmp_path / "syn.duckdb"
    _build_db(db)
    monkeypatch.setattr(probe, "run_case_in_subprocess",
                        lambda dst, s, k, t: "FATAL:Failed to delete all rows from index.")

    rc = probe.main(["--db", str(db), "--sample", "1", "--json",
                     "--workdir", str(tmp_path / "wd_cli1")])
    data = json.loads(capsys.readouterr().out)

    assert rc == 1, data
    assert data["ok"] is False
    assert data["corrupt"]


def test_cli_human_summary_not_json(tmp_path, capsys):
    """非 ``--json``：打印人类可读摘要（含结论行）。"""
    db = tmp_path / "syn.duckdb"
    _build_db(db)
    rc = probe.main(["--db", str(db), "--sample", "1",
                     "--workdir", str(tmp_path / "wd_cli_h")])
    out = capsys.readouterr().out

    assert rc == 0, out
    assert "索引写侧探针" in out
    assert "退出码 0" in out


# ─────────────────── 6. 副本清理失败必须可见（M19-D） ───────────────────

def test_remove_copy_clean_returns_empty(tmp_path):
    """正常删除：返回空列表，副本与其 ``.wal`` 都不在了。"""
    dst = tmp_path / "idxprobe_copy.duckdb"
    wal = Path(str(dst) + ".wal")
    dst.write_bytes(b"x")
    wal.write_bytes(b"y")

    assert probe._remove_copy(dst) == []
    assert not dst.exists() and not wal.exists()


def test_remove_copy_missing_files_is_noop(tmp_path):
    """文件本就不存在 → 空列表（不报假故障）。"""
    assert probe._remove_copy(tmp_path / "nope.duckdb") == []


def test_remove_copy_reports_unlink_failure(tmp_path, monkeypatch):
    """🔴 承重用例：``unlink`` 抛 OSError ⇒ **不得静默吞**，必须把路径带出来。

    证伪点：把 ``except OSError as exc: leftovers.append(...)`` 改回
    ``except OSError: pass`` → 本用例红（旧行为：无声泄漏整库副本）。
    """
    dst = tmp_path / "idxprobe_copy.duckdb"
    dst.write_bytes(b"x")

    def _boom(self, *a, **k):
        raise PermissionError("模拟杀软占用")

    monkeypatch.setattr(Path, "unlink", _boom)
    leftovers = probe._remove_copy(dst)

    assert leftovers, "删除失败被静默吞掉了（旧行为回归）"
    assert str(dst) in leftovers[0]
    assert "PermissionError" in leftovers[0], f"未带上异常类型：{leftovers[0]}"
    assert dst.exists(), "模拟的是删除失败，文件应仍在（否则用例前提不成立）"


def test_remove_copy_reports_rmdir_failure(tmp_path, monkeypatch):
    """目录清理失败同样要上报（否则空的 ``_idxprobe`` 目录静默残留）。"""
    d = tmp_path / "_idxprobe"
    d.mkdir()
    dst = d / "idxprobe_copy.duckdb"
    dst.write_bytes(b"x")

    def _boom(self, *a, **k):
        raise OSError("模拟目录占用")

    monkeypatch.setattr(Path, "rmdir", _boom)
    leftovers = probe._remove_copy(dst)

    assert leftovers and str(d) in leftovers[0], leftovers


def test_probe_surfaces_copy_leftover(tmp_path, monkeypatch):
    """🔴 承重用例（接线）：探针结果必须暴露 ``copy_leftover``。

    证伪点：把调用点改回「忽略 ``_remove_copy`` 返回值」→ 本用例红。
    """
    db = tmp_path / "plain.duckdb"
    conn = duckdb.connect(str(db))
    try:
        conn.execute("CREATE TABLE t (a INTEGER)")
        conn.execute("INSERT INTO t VALUES (1)")
    finally:
        conn.close()

    monkeypatch.setattr(probe, "_remove_copy", lambda dst: [str(dst) + " (模拟残留)"])
    r = probe.probe_index_write_path(db, workdir=tmp_path / "wd_left")

    assert r["copy_leftover"], "清理失败未反映到结果字典（静默泄漏整库副本）"
    assert "模拟残留" in r["copy_leftover"][0]
