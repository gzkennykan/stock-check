"""守卫：DuckDB 主键索引与数据一致性只读探针（退出码 4）。

背景
----
2026-09-26 / 09-27 / 09-30 三次每日同步的 (3) ``refresh_qfq`` 崩溃：

    _duckdb.ConstraintException: Constraint Error: Duplicate key
    "symbol: 000001, trade_date: 2026-09-28" violates primary key constraint.

根因＝``daily_kline`` 的主键 ART 索引与数据不一致（存在坏索引项）。症状：
等值查 ``count(*) WHERE symbol='000001'`` = 1250 少于全扫
``count(*) WHERE trim(symbol)='000001'`` = 1253。

``tools/check_db_integrity.py`` 新增的 ``probe_pk_index_consistency`` 能在
**下一次同步之前**用**纯只读**手段把这种坏库揪出来，并让退出码转 4。

**证伪力**（把被测逻辑改坏必须变红）：
  * 若 ``classify_pk_probe`` 恒返回 ``ok=True`` →
    ``test_load_bearing_mismatch_detected_000001`` /
    ``test_whole_table_mismatch_detected`` 变红；
  * 若 ``evaluate_exit_code`` 去掉 pk 分支 →
    ``test_exit_priority_pk_beats_bloat_returns_4`` 变红；
  * 若默认关掉 ``--pk-probe`` →
    ``test_cli_pk_probe_default_on_and_off`` 变红；
  * 若 ``probe_pk_index_consistency`` 不检查样本 →
    ``test_probe_synthetic_db_ok_and_checked`` 的 ``checked > 0`` 变红。

不碰生产库：纯函数用例喂数字；端到端用例用 ``tmp_path`` 造合成库；
CLI 用例全部 monkeypatch（``check_index_integrity`` / ``_connect_readonly`` /
``probe_pk_index_consistency``），绝不读 ``data_cache/stock_system.duckdb``。
"""
import importlib.util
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
        "check_db_integrity_cli_pk", CLI_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_CLI = _load_cli()
classify_pk_probe = _CLI.classify_pk_probe
probe_pk_index_consistency = _CLI.probe_pk_index_consistency
evaluate_exit_code = _CLI.evaluate_exit_code


class _FakeConn:
    """伪连接：CLI 只调 ``.close()``，供 monkeypatch 的 ``_connect_readonly`` 返回。"""

    def close(self) -> None:
        pass


# ─────────────────────── 纯函数：classify_pk_probe ───────────────────────

def test_load_bearing_mismatch_detected_000001():
    """承重断言：09-30 崩溃日的真实数字（eq=1250 < full=1253）必须被抓到。"""
    r = classify_pk_probe(
        6143068, 6143068,
        [{"symbol": "000001", "eq": 1250, "full": 1253}])

    assert r["ok"] is False, r
    assert r["checked"] == 1
    by_symbol = {m["symbol"]: m for m in r["mismatches"]}
    assert "000001" in by_symbol, r
    assert by_symbol["000001"]["diff"] == 3
    assert by_symbol["000001"]["eq"] == 1250
    assert by_symbol["000001"]["full"] == 1253


def test_healthy_all_consistent_is_ok():
    """健康输入：eq == full 且全表一致 → ok=True、无 mismatch。"""
    r = classify_pk_probe(
        6143068, 6143068,
        [{"symbol": "000001", "eq": 1253, "full": 1253}])

    assert r["ok"] is True, r
    assert r["mismatches"] == []
    assert r["whole_table"]["inconsistent"] is False


def test_whole_table_mismatch_detected():
    """全表层面不一致（无样本）也必须报 ok=False。"""
    r = classify_pk_probe(6143068, 6143000, [])

    assert r["ok"] is False, r
    assert r["whole_table"]["inconsistent"] is True
    assert r["whole_table"]["diff"] == -68  # full(6143000) - eq(6143068)


# ─────────────────── IO 层：probe_pk_index_consistency（合成库） ───────────────────

def _build_synthetic_db(path) -> None:
    """在 ``path`` 建一个带主键的小 ``daily_kline``（普通值，trim 无关）。"""
    conn = duckdb.connect(str(path))
    try:
        conn.execute(
            "CREATE TABLE daily_kline ("
            "  symbol VARCHAR(10) NOT NULL,"
            "  trade_date DATE NOT NULL,"
            "  close DOUBLE,"
            "  PRIMARY KEY (symbol, trade_date))")
        rows = []
        for i, sym in enumerate(
                ["000001", "000002", "300750", "600000", "600519"]):
            for d in range(1, 6):
                rows.append((sym, f"2026-09-{d:02d}", 1.0 + i))
        conn.executemany(
            "INSERT INTO daily_kline VALUES (?, ?, ?)", rows)
    finally:
        conn.close()


def test_probe_synthetic_db_ok_and_checked(tmp_path):
    """合成健康库端到端：探针 ok=True，且确实判定 > 0 个样本。"""
    db_file = tmp_path / "syn.duckdb"
    _build_synthetic_db(db_file)

    conn = duckdb.connect(str(db_file), read_only=True)
    try:
        r = probe_pk_index_consistency(conn, sample_size=20)
    finally:
        conn.close()

    assert r["ok"] is True, r
    assert r["checked"] > 0, r
    assert r["mismatches"] == []
    assert r["whole_table"]["inconsistent"] is False
    assert r["table"] == "daily_kline"
    assert r["key_col"] == "symbol"


# ─────────────────────── 纯函数：evaluate_exit_code 优先级 ───────────────────────

def test_exit_priority_pk_beats_bloat_returns_4():
    """pk 不一致（退出码 4）压过死块超阈（退出码 3）。"""
    result = {"ok": True, "db_size": {"free_pct": 45.0}}
    pk = {"ok": False,
          "mismatches": [{"symbol": "000001", "eq": 1250, "full": 1253, "diff": 3}],
          "checked": 1}
    assert evaluate_exit_code(result, 30.0, pk_result=pk) == 4


def test_exit_bloat_returns_3_when_pk_ok():
    result = {"ok": True, "db_size": {"free_pct": 45.0}}
    pk = {"ok": True, "mismatches": [], "checked": 1}
    assert evaluate_exit_code(result, 30.0, pk_result=pk) == 3


def test_exit_zero_when_all_healthy():
    result = {"ok": True, "db_size": {"free_pct": 5.0}}
    pk = {"ok": True, "mismatches": [], "checked": 1}
    assert evaluate_exit_code(result, 30.0, pk_result=pk) == 0


def test_exit_two_when_check_failed_beats_pk():
    """result["ok"] 为 False（体检失败）优先于 pk，返回 2。"""
    result = {"ok": False, "db_size": {"free_pct": 5.0}}
    pk = {"ok": False, "mismatches": [], "checked": 1}
    assert evaluate_exit_code(result, 30.0, pk_result=pk) == 2


def test_exit_legacy_signature_still_works():
    """旧签名（不传 pk_result）保持兼容：健康 & 无死块 → 0。"""
    assert evaluate_exit_code(
        {"ok": True, "db_size": {"free_pct": 5.0}}, 30.0) == 0


# ─────────────────────── CLI 集成（全部 monkeypatch，不碰生产库） ───────────────────────

def _patch_healthy_integrity(monkeypatch) -> None:
    """把 ``check_index_integrity`` 换成「等值查一致、无死块」的桩。"""
    monkeypatch.setattr(dbmod, "check_index_integrity",
                        lambda sample=200: {
                            "ok": True,
                            "db_size": {"total_blocks": 1, "used_blocks": 1,
                                        "free_blocks": 0, "free_pct": 5.0},
                            "total_rows": 5, "bad_symbols": [], "bad_dates": [],
                            "checked_symbols": 0, "checked_dates": 0,
                            "checked_at": "x"})


def test_cli_pk_probe_default_on_and_off(tmp_path, monkeypatch, capsys):
    """默认开启探针（不一致 → 4）；``--no-pk-probe`` 关掉后不再返回 4。"""
    _patch_healthy_integrity(monkeypatch)
    monkeypatch.setattr(dbmod, "DB_PATH", dbmod.DB_PATH)

    pk_bad = {"ok": False,
              "whole_table": {"eq": 1, "full": 1, "diff": 0,
                              "inconsistent": False},
              "mismatches": [{"symbol": "000001", "eq": 1250,
                              "full": 1253, "diff": 3}],
              "checked": 1}

    opened = []

    def _fake_open(_path):
        opened.append(_path)
        return _FakeConn(), None

    monkeypatch.setattr(_CLI, "_connect_readonly", _fake_open)
    monkeypatch.setattr(_CLI, "probe_pk_index_consistency",
                        lambda conn, **kw: dict(pk_bad))

    # 默认：探针开启 → 命中不一致 → 4（若默认关闭，这里会是 0，测试变红）
    rc = _CLI.main(["--db", str(tmp_path / "x.duckdb")])
    assert rc == 4, capsys.readouterr().out
    assert len(opened) == 1

    # --no-pk-probe --no-index-probe：两个索引探针都关闭 → 不再返回 4，
    # 且完全不打开库（M13-A 起「全库索引探针」默认开启并与主键探针共用
    # 同一条裸只读连接，故「不碰库」需两个探针一并关掉）
    rc2 = _CLI.main(["--db", str(tmp_path / "x.duckdb"),
                     "--no-pk-probe", "--no-index-probe"])
    assert rc2 == 0, capsys.readouterr().out
    assert len(opened) == 1


def test_cli_pk_consistent_bloat_returns_3(tmp_path, monkeypatch, capsys):
    """探针一致但死块超阈 → 3（证明 pk 一致不会误报 4）。"""
    monkeypatch.setattr(dbmod, "check_index_integrity",
                        lambda sample=200: {
                            "ok": True,
                            "db_size": {"total_blocks": 1, "used_blocks": 1,
                                        "free_blocks": 0, "free_pct": 45.0},
                            "total_rows": 5, "bad_symbols": [], "bad_dates": [],
                            "checked_symbols": 0, "checked_dates": 0,
                            "checked_at": "x"})
    monkeypatch.setattr(dbmod, "DB_PATH", dbmod.DB_PATH)
    monkeypatch.setattr(_CLI, "_connect_readonly",
                        lambda p: (_FakeConn(), None))
    monkeypatch.setattr(_CLI, "probe_pk_index_consistency",
                        lambda conn, **kw: {"ok": True, "mismatches": [],
                                            "checked": 1,
                                            "whole_table": {"eq": 1, "full": 1,
                                                            "diff": 0,
                                                            "inconsistent": False}})

    rc = _CLI.main(["--db", str(tmp_path / "x.duckdb")])

    assert rc == 3, capsys.readouterr().out


def test_cli_json_includes_pk_index(tmp_path, monkeypatch, capsys):
    """``--json`` 输出新增 ``pk_index`` 键，且保留既有键。"""
    import json

    _patch_healthy_integrity(monkeypatch)
    monkeypatch.setattr(dbmod, "DB_PATH", dbmod.DB_PATH)
    monkeypatch.setattr(_CLI, "_connect_readonly",
                        lambda p: (_FakeConn(), None))
    monkeypatch.setattr(_CLI, "probe_pk_index_consistency",
                        lambda conn, **kw: {"ok": True, "mismatches": [],
                                            "checked": 1,
                                            "whole_table": {"eq": 1, "full": 1,
                                                            "diff": 0,
                                                            "inconsistent": False}})

    rc = _CLI.main(["--db", str(tmp_path / "x.duckdb"), "--json"])

    assert rc == 0, capsys.readouterr().out
    data = json.loads(capsys.readouterr().out)
    assert data["pk_index"]["ok"] is True
    assert data["pk_index"]["checked"] == 1
    # 既有键未被动过
    assert "bloat_exceeded" in data
    assert "free_pct_limit" in data
    assert "db_size" in data


# ─────────── 防弄瞎守卫（M13-2）：探针不得被止血 SET 掩盖 ───────────
#
# 既有 `check_index_integrity` 走 `get_connection()`（带
# `SET disabled_optimizers='filter_pushdown'`），而对本类损坏它是**瞎的**。
# 本探针的价值恰恰在于「用默认优化器的干净只读连接」——下面两条守死这一点。

class _ZeroRel:
    """伪造「等值查命中 0 行」的结果对象。"""

    def fetchone(self):
        return (0,)

    def fetchall(self):
        return []

    def df(self):
        return None


class _RowLossConn:
    """模拟「默认优化器下等值查丢行」：``symbol = ?`` 计数返回 0，其余走真连接。"""

    def __init__(self, real):
        self._real = real

    def execute(self, query, params=()):
        if "symbol = ?" in query:
            return _ZeroRel()
        return self._real.execute(query, params) if params else self._real.execute(query)

    def __getattr__(self, name):
        return getattr(self._real, name)


class _HemostaticConn:
    """模拟「经 ``get_connection()`` 的连接」（带止血 ``SET disabled_optimizers=
    'filter_pushdown'``）：等值查 ``symbol = ?`` 与全扫 ``trim(symbol) = ?`` 一致
    （zone-map 丢行被掩盖）。

    这里把 ``symbol = ?`` 改写成 ``trim(symbol) = ?`` 执行，等价于「丢行被掩盖」。
    """

    def __init__(self, real):
        self._real = real

    def execute(self, query, params=()):
        if "symbol = ?" in query:
            return self._real.execute(
                "SELECT count(*) FROM daily_kline WHERE trim(symbol) = ?", params)
        return self._real.execute(query, params) if params else self._real.execute(query)

    def __getattr__(self, name):
        return getattr(self._real, name)


def test_probe_catches_rowloss_but_hemostatic_conn_masks(tmp_path):
    """判别性：同一「等值查丢行」输入，

    * 默认优化器连接（探针实际使用的）→ **报不一致**；
    * 止血 SET 连接（``get_connection`` 风格）→ **被掩盖**（不再报）。

    证明本探针抓到的正是「止血 SET 会掩盖、而默认优化器会暴露」的那类损坏。
    """
    db = tmp_path / "blind.duckdb"
    _build_synthetic_db(db)
    real = duckdb.connect(str(db), read_only=True)
    try:
        caught = probe_pk_index_consistency(_RowLossConn(real), sample_size=20)
        masked = probe_pk_index_consistency(_HemostaticConn(real), sample_size=20)
    finally:
        real.close()

    assert caught["ok"] is False, "探针没能抓到『等值查丢行』——它被弄瞎了"
    assert caught["mismatches"], caught
    assert masked["ok"] is True, "止血连接应掩盖该不一致（否则本用例失去判别力）"


def test_main_hands_probe_a_pushdown_enabled_connection(tmp_path, monkeypatch):
    """防回归：``main`` 交给探针的连接必须**未**禁用 filter_pushdown。

    若有人把 ``main`` / ``_connect_readonly`` 「好心」改回走
    ``data.database.get_connection()``（它执行 ``SET disabled_optimizers=
    'filter_pushdown'``），本条立即变红 —— 因为一旦禁用 filter_pushdown，
    探针对该类损坏就瞎了。
    """
    db = tmp_path / "spy.duckdb"
    _build_synthetic_db(db)
    _patch_healthy_integrity(monkeypatch)
    monkeypatch.setattr(dbmod, "DB_PATH", dbmod.DB_PATH)

    seen: dict = {}
    real_probe = _CLI.probe_pk_index_consistency

    def _spy(conn, **kw):
        seen["disabled"] = conn.execute(
            "SELECT current_setting('disabled_optimizers')").fetchone()[0]
        return real_probe(conn, **kw)

    monkeypatch.setattr(_CLI, "probe_pk_index_consistency", _spy)

    rc = _CLI.main(["--db", str(db)])

    assert "disabled" in seen, "探针未运行"
    assert rc == 0, "健康合成库应返回 0"
    assert "filter_pushdown" not in (seen["disabled"] or "").lower(), (
        f"探针连接禁用了 filter_pushdown（会被弄瞎）：{seen['disabled']!r}")

