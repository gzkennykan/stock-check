"""W2 —— ``tools/sync_market_extras.py`` 的防回退守卫（**不联网、不写库**）。

本文件只测 ``tools/sync_market_extras.py`` 的**编排逻辑**（串行 / 独立失败 / 退出码 /
--only / --dry-run / --db），所有 fetcher 与 db 探针都被 monkeypatch 成桩，
不触网、不碰生产库。

🔴 证伪力映射（把下列实现回退，对应断言必变红 —— 请勿删除这些用例）
--------------------------------------------------------------------------------
* 把每项的 ``try/except`` 去掉（改裸调用）
    → ``test_one_failure_does_not_abort_rest`` 变红（异常外泄，rc 非 4，且余项不被调用）。
* ``--dry-run`` 忘了真正拦住写库（例如忽略 dry_run 直接调原 ``insert_*``）
    → ``test_dry_run_calls_no_insert`` 变红（spy 被调用）。
* ``--only`` 不再限制选择集（总是跑全部）
    → ``test_only_limits_selection`` 变红。
* ``apply_db_override`` 覆盖无效（例如只改局部变量、未改 ``data.database.DB_PATH``）
    → ``test_db_override_changes_db_path`` 变红。
* 去掉「wall-clock 项非交易日 skip」守卫
    → ``test_wall_clock_items_skip_when_not_trading_day`` 变红（runner 被调用）。
* 写库失败被 fetcher 吞掉后不再判 FAIL（例如不检查被吞异常）
    → ``test_swallowed_insert_error_becomes_fail`` 变红（会被谎报成 SKIP/rc0）。
* 未知 ``--only`` 不再报用法错误
    → ``test_unknown_only_returns_usage`` 变红。
"""
from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import pandas as pd
import pytest

import tools.sync_market_extras as sync

# ────────────────────────── 夹具与工具 ──────────────────────────

@pytest.fixture(autouse=True)
def _restore_db_inserts():
    """每个用例前后还原 ``data.database.insert_*``，避免包装器泄漏到其他测试。"""
    import data.database as dbmod
    saved = {n: getattr(dbmod, n) for n in sync._INSERT_FNS}
    yield
    for n, v in saved.items():
        setattr(dbmod, n, v)


def _spy(return_value=7):
    calls: list = []

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return return_value

    spy.calls = calls
    return spy


class _FakeDate:
    """替身 ``datetime.date``：只提供 run() 用到的 ``today().isoformat()``。"""

    def __init__(self, iso: str):
        self._iso = iso

    def today(self):
        return self

    def isoformat(self) -> str:
        return self._iso


def _item(key, table, date_col, runner, insert_names=(), requires_trading_day=False):
    return sync.RefreshItem(key, table, date_col, tuple(insert_names), runner,
                            requires_trading_day)


def _patch_common(monkeypatch, items, base_date="2026-10-09", today="2026-10-09", probe=None):
    monkeypatch.setattr(sync, "ITEMS", tuple(items))
    monkeypatch.setattr(sync, "_get_base_date", lambda: base_date)
    monkeypatch.setattr(sync, "date", _FakeDate(today))
    monkeypatch.setattr(sync, "apply_db_override", lambda db: None)
    monkeypatch.setattr(sync, "_news_symbols", list)
    monkeypatch.setattr(sync, "_db_probe",
                        probe if probe is not None else (lambda t, c: (1, "2026-10-09")))


# ────────────────────────── 用例 ──────────────────────────

def test_dry_run_calls_no_insert(monkeypatch, capsys):
    """``--dry-run`` 不得调用任何 ``insert_*``（真跑一次作为对照，证明开关承重）。"""
    import data.database as dbmod
    spy = _spy()
    dbmod.insert_lhb_daily = spy

    def runner(base, today):
        import data.database as db
        return db.insert_lhb_daily(pd.DataFrame({"a": [1]}))

    _patch_common(monkeypatch, [
        _item("lhb", "lhb_daily", "trade_date", runner, ("insert_lhb_daily",), True),
    ])

    rc = sync.main(["--dry-run"])
    assert rc == sync.EXIT_OK
    assert spy.calls == [], "dry-run 竟然调用了 insert_lhb_daily（未真正拦住写库）"
    assert "dry-run" in capsys.readouterr().out

    # 对照：非 dry-run 时必须写到 insert（否则上面的断言是空操作）。
    rc2 = sync.main([])
    assert rc2 == sync.EXIT_OK
    assert len(spy.calls) == 1, "非 dry-run 未调用 insert —— dry-run 测试失去对照"


def test_one_failure_does_not_abort_rest(monkeypatch, capsys):
    """某一项抛异常 → 其余项仍被调用、rc=4、失败清单含该项。"""
    b_spy = _spy()

    def runner_a(base, today):
        raise RuntimeError("boom-A")

    def runner_b(base, today):
        b_spy()

    _patch_common(monkeypatch, [
        _item("a", "tbl_a", "trade_date", runner_a),
        _item("b", "tbl_b", "trade_date", runner_b),
    ])

    rc = sync.main([])
    assert rc == sync.EXIT_FAILED, "有失败项时退出码必须为 4"
    out = capsys.readouterr().out
    assert "a |" in out and "FAIL" in out
    assert "boom-A" in out, "失败原因（异常原文）必须打进 stdout"
    assert "FAILED items: a" in out, "末尾必须打印失败清单"
    assert len(b_spy.calls) == 1, "前一项失败后，后续项仍必须被执行"


def test_all_ok_returns_zero(monkeypatch, capsys):
    """全部成功 → rc=0，且每项都被执行。"""
    calls: list = []

    def runner(base, today):
        calls.append(1)

    seq = iter([(1, "2026-09-30"), (2, "2026-10-09"),
                (1, "2026-09-30"), (2, "2026-10-09")])

    def probe(t, c):
        return next(seq)

    _patch_common(monkeypatch, [
        _item("a", "tbl_a", "trade_date", runner),
        _item("b", "tbl_b", "trade_date", runner),
    ], probe=probe)

    rc = sync.main([])
    assert rc == sync.EXIT_OK
    out = capsys.readouterr().out
    assert "all items OK" in out
    assert len(calls) == 2


def test_only_limits_selection(monkeypatch, capsys):
    """``--only`` 只跑指定项；支持逗号分隔。"""
    a_spy = _spy()
    b_spy = _spy()

    _patch_common(monkeypatch, [
        _item("a", "tbl_a", "trade_date", lambda b, t: a_spy()),
        _item("b", "tbl_b", "trade_date", lambda b, t: b_spy()),
    ])

    rc = sync.main(["--only", "a"])
    assert rc == sync.EXIT_OK
    assert len(a_spy.calls) == 1
    assert len(b_spy.calls) == 0, "--only a 时不得执行 b"

    a_spy.calls.clear()
    b_spy.calls.clear()
    rc = sync.main(["--only", "a,b"])
    assert rc == sync.EXIT_OK
    assert len(a_spy.calls) == 1 and len(b_spy.calls) == 1


def test_db_override_changes_db_path(monkeypatch, tmp_path):
    """``--db`` 必须真正把 ``data.database.DB_PATH`` 改掉（否则副本自测会写生产库）。"""
    import data.database as dbmod
    target = tmp_path / "w2_override.duckdb"
    target.write_bytes(b"")
    monkeypatch.setattr(dbmod, "DB_PATH", dbmod.DB_PATH)  # 记录原值以便还原

    calls: list = []

    def runner(base, today):
        calls.append(1)

    monkeypatch.setattr(sync, "ITEMS", (_item("x", "stock_news", "pub_date", runner),))
    monkeypatch.setattr(sync, "_get_base_date", lambda: "2026-10-09")
    monkeypatch.setattr(sync, "_db_probe", lambda t, c: (0, None))
    monkeypatch.setattr(sync, "_news_symbols", list)

    rc = sync.main(["--db", str(target)])
    assert rc == sync.EXIT_OK
    assert str(dbmod.DB_PATH) == str(target), "DB_PATH 未被 --db 覆盖（副本自测不安全）"
    assert len(calls) == 1


def test_unknown_only_returns_usage(monkeypatch, capsys):
    """未知 ``--only`` 项 → 退出码 2（用法错误），且不执行任何项。"""
    _patch_common(monkeypatch, [])
    rc = sync.main(["--only", "does_not_exist"])
    assert rc == sync.EXIT_USAGE
    assert "未知" in capsys.readouterr().out


def test_db_missing_returns_usage(monkeypatch, tmp_path, capsys):
    """``--db`` 指向不存在的文件 → 退出码 2。"""
    monkeypatch.setattr(sync, "ITEMS", ())
    monkeypatch.setattr(sync, "_get_base_date", lambda: "2026-10-09")
    monkeypatch.setattr(sync, "_db_probe", lambda t, c: (0, None))
    rc = sync.main(["--db", str(tmp_path / "nope.duckdb")])
    assert rc == sync.EXIT_USAGE
    assert "用法错误" in capsys.readouterr().out


def test_wall_clock_items_skip_when_not_trading_day(monkeypatch, capsys):
    """非交易日（today != base_date）时，wall-clock 项必须 skip 且不算失败。"""
    spy = _spy()
    _patch_common(monkeypatch, [
        _item("lhb", "lhb_daily", "trade_date", lambda b, t: spy(),
              ("insert_lhb_daily",), requires_trading_day=True),
    ], base_date="2026-09-30", today="2026-10-09")

    rc = sync.main([])
    assert rc == sync.EXIT_OK, "skip 不算失败，退出码必须为 0"
    assert spy.calls == [], "非交易日仍然调用了 wall-clock 项（会写出非交易日快照）"
    assert "SKIP" in capsys.readouterr().out


def test_swallowed_insert_error_becomes_fail(monkeypatch, capsys):
    """fetcher 把写库异常吞掉（如 lhb 主键冲突）时，工具必须判 FAIL 而非谎报 SKIP。"""
    import data.database as dbmod

    def boom(*args, **kwargs):
        raise RuntimeError('PRIMARY KEY violation duplicate key "002487, 2026-10-09"')

    dbmod.insert_lhb_daily = boom

    def runner(base, today):
        import contextlib

        import data.database as db
        with contextlib.suppress(RuntimeError):
            db.insert_lhb_daily(pd.DataFrame({"a": [1]}))  # 模拟 fetcher 吞掉写库失败
        return pd.DataFrame({"a": [1]})

    _patch_common(monkeypatch, [
        _item("lhb", "lhb_daily", "trade_date", runner, ("insert_lhb_daily",), True),
    ])

    rc = sync.main([])
    assert rc == sync.EXIT_FAILED, "写库被吞掉也必须 rc=4（否则静默坏掉无人知）"
    out = capsys.readouterr().out
    assert "FAIL" in out
    assert "002487" in out, "被吞掉的异常原文必须打进 stdout"
    assert "FAILED items: lhb" in out
