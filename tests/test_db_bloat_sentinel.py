"""守卫：DuckDB 死块比例哨兵（退出码 3）必须真的反映到进程退出码。

背景
----
`tools/check_db_integrity.py` 过去只在摘要里 print「free_pct 偏高」，
`main()` 永远返回 `0 if ok else 2`。也就是说**死块超阈永远不影响退出码**，
调度 / CI 根本收不到这个信号（等于没有哨兵）。

本文件把「死块超阈 → 退出码 3」钉死。**证伪力**：
若回退 `evaluate_exit_code` 里的死块分支（或把它恒返回 0/2），
则 `test_pure_bloat_exceeds_returns_3`、`test_cli_returns_3_on_bloat`
会立即变红 —— 这正是本守卫承重的那条。

不变量：
  * 纯函数 `evaluate_exit_code`：不一致(2) > 死块超阈(3) > 健康(0)；
  * `bloat_exceeded`：严格大于才算超阈；None / 缺字段 → False（不误报）；
  * CLI 集成：monkeypatch `data.database.check_index_integrity` 返回合成
    结果，**完全不触碰生产库**。

不碰生产库：本文件所有 CLI 用例都 monkeypatch 掉体检函数，不会读到
`data_cache/stock_system.duckdb`。
"""
import importlib.util
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import data.database as dbmod  # noqa: E402

CLI_PATH = _ROOT / "tools" / "check_db_integrity.py"


def _load_cli():
    """按文件路径加载 CLI 模块（tools/ 不是包，无法直接 import）。"""
    spec = importlib.util.spec_from_file_location(
        "check_db_integrity_cli", CLI_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _synthetic(*, ok: bool = True, free_pct: float = 45.0) -> dict:
    """构造一份与真实 ``check_index_integrity`` 同形的结果 dict。"""
    return {
        "ok": ok,
        "db_size": {"total_blocks": 1943, "used_blocks": 1928,
                    "free_blocks": 15, "free_pct": free_pct},
        "total_rows": 1,
        "bad_symbols": [],
        "bad_dates": [],
        "checked_symbols": 0,
        "checked_dates": 0,
        "checked_at": "x",
    }


# ─────────────────────── 纯函数：evaluate_exit_code ───────────────────────

def test_pure_healthy_no_bloat_returns_0():
    assert dbmod_evaluate({"ok": True, "db_size": {"free_pct": 5.0}}, 30.0) == 0


def test_pure_bloat_exceeds_returns_3():
    """承重断言：死块超阈必须变 3（回退此分支 → 本条变红）。"""
    assert dbmod_evaluate(
        {"ok": True, "db_size": {"free_pct": 45.0}}, 30.0) == 3


def test_pure_inconsistent_beats_bloat_returns_2():
    """等值查不一致优先级最高，压过死块告警。"""
    assert dbmod_evaluate(
        {"ok": False, "db_size": {"free_pct": 45.0}}, 30.0) == 2


def test_pure_no_bloat_alert_disables_3():
    """--no-bloat-alert：死块超阈也不改退出码（退回 0）。"""
    assert dbmod_evaluate(
        {"ok": True, "db_size": {"free_pct": 45.0}}, 30.0,
        bloat_alert=False) == 0


# ─────────────────────── 纯函数：bloat_exceeded 边界 ───────────────────────

def test_bloat_boundary_equal_is_false():
    """严格大于：恰好等于阈值不算超阈。"""
    assert dbmod_bloat({"db_size": {"free_pct": 30.0}}, 30.0) is False


def test_bloat_boundary_just_above_is_true():
    assert dbmod_bloat({"db_size": {"free_pct": 30.01}}, 30.0) is True


def test_bloat_none_free_pct_is_false():
    assert dbmod_bloat({"db_size": {"free_pct": None}}, 30.0) is False


def test_bloat_missing_db_size_is_false():
    assert dbmod_bloat({}, 30.0) is False
    assert dbmod_bloat({"db_size": None}, 30.0) is False


# ─────────────────────── CLI 集成（不碰生产库） ───────────────────────

def _patch_integrity(monkeypatch, result: dict) -> None:
    """把 data.database.check_index_integrity 换成返回合成结果的桩。

    main() 里是 `import data.database as dbmod` 后属性查找
    `dbmod.check_index_integrity(...)`，因此打在模块属性上即可生效。
    """
    monkeypatch.setattr(dbmod, "check_index_integrity",
                        lambda sample=200: dict(result))


def test_cli_returns_3_on_bloat(tmp_path, monkeypatch, capsys):
    cli = _load_cli()
    _patch_integrity(monkeypatch, _synthetic(free_pct=45.0))
    # 防 DB_PATH 全局污染：记录原值，收尾自动还原。
    monkeypatch.setattr(dbmod, "DB_PATH", dbmod.DB_PATH)

    rc = cli.main(["--db", str(tmp_path / "x.duckdb")])

    assert rc == 3, capsys.readouterr().out
    out = capsys.readouterr().out
    assert "compact_duckdb" in out
    assert "3" in out


def test_cli_no_bloat_alert_returns_0(tmp_path, monkeypatch, capsys):
    cli = _load_cli()
    _patch_integrity(monkeypatch, _synthetic(free_pct=45.0))
    monkeypatch.setattr(dbmod, "DB_PATH", dbmod.DB_PATH)

    rc = cli.main(["--db", str(tmp_path / "x.duckdb"), "--no-bloat-alert"])

    assert rc == 0, capsys.readouterr().out


def test_cli_json_reports_bloat_fields(tmp_path, monkeypatch, capsys):
    cli = _load_cli()
    _patch_integrity(monkeypatch, _synthetic(free_pct=45.0))
    monkeypatch.setattr(dbmod, "DB_PATH", dbmod.DB_PATH)

    rc = cli.main(["--db", str(tmp_path / "x.duckdb"), "--json"])

    assert rc == 3, capsys.readouterr().out
    data = json.loads(capsys.readouterr().out)
    assert data["bloat_exceeded"] is True
    assert data["free_pct_limit"] == 30.0


def test_cli_json_custom_threshold(tmp_path, monkeypatch, capsys):
    """--max-free-pct 自定义阈值：阈值抬高到 50 → 45% 不再超阈 → 0。"""
    cli = _load_cli()
    _patch_integrity(monkeypatch, _synthetic(free_pct=45.0))
    monkeypatch.setattr(dbmod, "DB_PATH", dbmod.DB_PATH)

    rc = cli.main(["--db", str(tmp_path / "x.duckdb"),
                   "--json", "--max-free-pct", "50"])

    assert rc == 0, capsys.readouterr().out
    data = json.loads(capsys.readouterr().out)
    assert data["bloat_exceeded"] is False
    assert data["free_pct_limit"] == 50.0


# ─────────────────────── 辅助：绑定到被加载模块的纯函数 ───────────────────────
# CLI 模块按文件路径加载，其纯函数与 data.database 无关；这里复用同一份
# 源码，确保测的就是生产实现（而非复制品）。

_CLI_MODULE = _load_cli()
dbmod_evaluate = _CLI_MODULE.evaluate_exit_code
dbmod_bloat = _CLI_MODULE.bloat_exceeded
