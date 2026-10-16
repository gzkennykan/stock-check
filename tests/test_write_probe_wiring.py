"""接线守卫：写侧索引探针 `--write-probe` 必须真的反映到退出码 **5**。

背景
----
`tools/index_write_probe.py`（M13-B）能在**库副本**上抓出「读侧完全看不见」的
ART 索引损坏（幂等 UPDATE 的 `COMMIT` 抛 `Failed to delete all rows from index`）。
但「探针能抓」≠「CLI 会把它报成退出码」——本文件把这条接线钉死。

证伪力（每条都能让变异版变红）
  * 回退 `evaluate_exit_code` 的 5 分支 → `test_pure_write_corrupt_returns_5` 红；
  * `main()` 的 `return` 里漏掉 `write_result=` → `test_cli_returns_5_*` 红；
  * 把「探针未能运行(`ok=None`)」也当成损坏 → `test_pure_write_not_run_is_not_corrupt` 红；
  * 把 `--write-probe` 改成默认开启 → `test_cli_write_probe_off_by_default` 红。

不碰生产库：所有用例都用 `tmp_path` 的临时库，并把探针模块加载器 monkeypatch
成假模块；**不会复制或打开** `data_cache/stock_system.duckdb`。
"""
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import data.database as dbmod  # noqa: E402

CLI_PATH = _ROOT / "tools" / "check_db_integrity.py"


def _load_cli():
    """按文件路径加载 CLI 模块（tools/ 不是包，无法直接 import）。"""
    spec = importlib.util.spec_from_file_location(
        "cdi_wiring", CLI_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_CLI = _load_cli()
dbmod_evaluate = _CLI.evaluate_exit_code


def _synthetic_ok(**over) -> dict:
    """与真实 ``check_index_integrity`` 同形的健康结果。"""
    r = {
        "ok": True,
        "db_size": {"total_blocks": 10, "used_blocks": 10,
                    "free_blocks": 0, "free_pct": 1.0},
        "total_rows": 1,
        "bad_symbols": [], "bad_dates": [],
        "checked_symbols": 0, "checked_dates": 0,
        "checked_at": "x",
    }
    r.update(over)
    return r


class _FakeProbeModule:
    """假探针模块：可指定返回结果，或让调用直接抛异常。"""

    def __init__(self, result=None, raises=None):
        self.calls = []
        self._result = result
        self._raises = raises

    def probe_index_write_path(self, db_path, **kwargs):
        self.calls.append((db_path, kwargs))
        if self._raises is not None:
            raise self._raises
        return dict(self._result or {})


def _patch_cli(monkeypatch, *, integrity=None, probe_module=None):
    """统一打桩：体检函数 + 探针模块加载器 + 还原 DB_PATH 全局。"""
    monkeypatch.setattr(dbmod, "check_index_integrity",
                        lambda sample=200: dict(integrity or _synthetic_ok()))
    monkeypatch.setattr(dbmod, "DB_PATH", dbmod.DB_PATH)
    if probe_module is not None:
        monkeypatch.setattr(_CLI, "_load_write_probe_module",
                            lambda: probe_module)


# ─────────────────────── 纯函数：优先级与语义边界 ───────────────────────

def test_pure_write_corrupt_returns_5():
    """承重断言：写侧确认损坏 → 退出码 5。"""
    rc = dbmod_evaluate(_synthetic_ok(), 30.0, write_result={
        "ok": False, "corrupt": [{"table": "lhb_daily", "column": "trade_date",
                                  "key": "2026-09-30", "error": "FATAL:x"}]})
    assert rc == 5


def test_pure_write_clean_returns_0():
    assert dbmod_evaluate(_synthetic_ok(), 30.0,
                          write_result={"ok": True, "corrupt": [], "clean": []}) == 0


def test_pure_write_not_run_is_not_corrupt():
    """``ok=None``（探针未能运行）**不算**损坏，不得返回 5。"""
    assert dbmod_evaluate(_synthetic_ok(), 30.0,
                          write_result={"ok": None, "error": "磁盘不足"}) == 0


def test_pure_write_absent_keeps_old_behavior():
    """不传 write_result（默认关闭）时行为与旧版完全一致。"""
    assert dbmod_evaluate(_synthetic_ok(), 30.0) == 0
    assert dbmod_evaluate(_synthetic_ok(), 30.0, write_result=None) == 0


def test_priority_2_beats_5():
    """等值查不一致（2）优先级高于写侧（5）。"""
    assert dbmod_evaluate(_synthetic_ok(ok=False), 30.0,
                          write_result={"ok": False}) == 2


def test_priority_5_beats_4():
    """写侧确认损坏（5）优先于读侧索引不一致（4）。"""
    bad_pk = {"ok": False, "whole_table": {}, "mismatches": []}
    assert dbmod_evaluate(_synthetic_ok(), 30.0, pk_result=bad_pk,
                          write_result={"ok": False}) == 5
    bad_idx = {"ok": False, "mismatches": []}
    assert dbmod_evaluate(_synthetic_ok(), 30.0, index_result=bad_idx,
                          write_result={"ok": False}) == 5


def test_priority_5_beats_3():
    """写侧确认损坏（5）优先于死块告警（3）。"""
    assert dbmod_evaluate(_synthetic_ok(db_size={"free_pct": 45.0}), 30.0,
                          write_result={"ok": False}) == 5


# ─────────────────────── CLI 集成（假探针模块，不碰生产库） ───────────────────────

def test_cli_returns_5_when_write_probe_finds_corruption(tmp_path,
                                                         monkeypatch, capsys):
    fake = _FakeProbeModule(result={"ok": False, "corrupt": [
        {"table": "lhb_daily", "column": "trade_date",
         "key": "2026-09-30", "error": "FATAL: ..."}], "clean": []})
    _patch_cli(monkeypatch, probe_module=fake)

    rc = _CLI.main(["--db", str(tmp_path / "x.duckdb"), "--write-probe"])

    out = capsys.readouterr().out
    assert rc == 5, out
    assert "退出码 5" in out
    assert fake.calls, "探针必须被真正调用"


def test_cli_write_probe_off_by_default(tmp_path, monkeypatch, capsys):
    """未传 --write-probe 时**不得调用**探针（默认关闭，避免复制 610 MB）。"""
    fake = _FakeProbeModule(raises=AssertionError("不应被调用"))
    _patch_cli(monkeypatch, probe_module=fake)

    rc = _CLI.main(["--db", str(tmp_path / "x.duckdb")])

    assert rc == 0, capsys.readouterr().out
    assert fake.calls == []


def test_cli_json_has_write_probe_and_pure_json(tmp_path, monkeypatch, capsys):
    """--json 模式：追加 write_probe 键，且 stdout 只能是合法 JSON。"""
    fake = _FakeProbeModule(result={"ok": False, "corrupt": [
        {"table": "t", "column": "c", "key": "k", "error": "FATAL:x"}],
        "clean": [], "elapsed_s": 1.0})
    _patch_cli(monkeypatch, probe_module=fake)

    rc = _CLI.main(["--db", str(tmp_path / "x.duckdb"), "--write-probe", "--json"])

    out = capsys.readouterr().out
    data = json.loads(out)          # 不合法 JSON 会直接抛
    assert rc == 5, out
    assert data["write_probe"]["ok"] is False
    assert data["write_probe"]["corrupt"]


def test_cli_write_probe_unavailable_does_not_change_rc(tmp_path,
                                                        monkeypatch, capsys):
    """探针模块缺失（None）→ 优雅降级、**不改退出码**。"""
    _patch_cli(monkeypatch, probe_module=None)
    monkeypatch.setattr(_CLI, "_load_write_probe_module", lambda: None)

    rc = _CLI.main(["--db", str(tmp_path / "x.duckdb"), "--write-probe"])

    out = capsys.readouterr().out
    assert rc == 0, out
    assert "写侧索引探针未能运行" in out


def test_run_write_probe_swallows_guard_value_error(tmp_path, monkeypatch):
    """护栏抛 ValueError（副本==源库）→ 归一化为 ok=None，不得冒泡。"""
    fake = _FakeProbeModule(raises=ValueError("副本路径等于源库路径"))
    monkeypatch.setattr(_CLI, "_load_write_probe_module", lambda: fake)

    class _Args:
        write_probe_sample = 5
        write_probe_workdir = ""
        write_probe_keep_copy = False

    r = _CLI._run_write_probe(tmp_path / "x.duckdb", _Args())

    assert r["ok"] is None
    assert "拒绝执行" in r["error"]


def test_load_write_probe_module_finds_real_file():
    """真模块必须能被按路径加载，且暴露约定接口。"""
    m = _CLI._load_write_probe_module()
    assert m is not None, "tools/index_write_probe.py 应存在且可加载"
    assert callable(m.probe_index_write_path)


def test_write_probe_sample_flag_reaches_module(tmp_path, monkeypatch):
    """--write-probe-sample / --write-probe-keep-copy 必须透传进探针。"""
    fake = _FakeProbeModule(result={"ok": True, "corrupt": [], "clean": []})
    _patch_cli(monkeypatch, probe_module=fake)

    rc = _CLI.main(["--db", str(tmp_path / "x.duckdb"), "--write-probe",
                    "--write-probe-sample", "9", "--write-probe-keep-copy"])
    assert rc == 0
    _, kwargs = fake.calls[0]
    assert kwargs["sample_size"] == 9
    assert kwargs["keep_copy"] is True


def test_write_probe_runs_before_integrity_check(tmp_path, monkeypatch, capsys):
    """🔴 顺序不变量：写侧探针必须在 `check_index_integrity` **之前**跑。

    根因（2026-10-16 实测）：`check_index_integrity` 经 `get_connection()` 缓存
    一条 `read_only=False` 连接，而 `_SharedConnection.close()` 是 no-op ⇒ 该进程
    后续 `shutil.copy2` 库文件会直接 `WinError 32 另一个程序正在使用此文件`，
    写侧探针永远「未能运行」。故顺序不可交换 —— 本用例把它钉死。
    """
    order = []
    monkeypatch.setattr(dbmod, "DB_PATH", dbmod.DB_PATH)

    def _integrity(sample=200):
        order.append("integrity")
        return _synthetic_ok()

    def _write_probe(db_path, **kwargs):
        order.append("write_probe")
        return {"ok": True, "corrupt": [], "clean": []}

    monkeypatch.setattr(dbmod, "check_index_integrity", _integrity)
    monkeypatch.setattr(_CLI, "_load_write_probe_module", lambda: types.SimpleNamespace(
        probe_index_write_path=_write_probe))

    rc = _CLI.main(["--db", str(tmp_path / "x.duckdb"), "--write-probe"])

    assert rc == 0, capsys.readouterr().out
    assert order == ["write_probe", "integrity"], (
        f"写侧探针必须先于体检运行，实际顺序={order}")


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))
