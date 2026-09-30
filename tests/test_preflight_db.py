"""M13 守卫 —— ``tools/preflight_db.py`` 的前置库自检（**纯函数 + 有界重试**）。

背景（为什么需要这个守卫）
--------------------------
``data/database.py`` 的 ``get_connection()`` 是进程级单例、``close()`` 为 no-op，且
**即使传 ``read_only=True`` 也以 ``read_only=False`` 打开** → Streamlit 应用常驻即
独占 ``data_cache/stock_system.duckdb``。计划任务 18:00 触发 ``sync_daily.bat`` 时，
第一步（``data.sync tdx``）即锁冲突；而该脚本每步 fail-fast，于是当天数据静默丢失。
``tools/preflight_db.py`` 把这一情形变成「早失败 + 明确提示 + 有界自愈」。

本文件**不联网、不碰生产库**（集成用例只用 ``tmp_path`` 下自建的小库，或用 monkeypatch
替换 ``duckdb.connect``）。

🔴 证伪力映射（把实现改坏，下列断言必变红）
-------------------------------------------
* 放宽/收紧 ``_LOCK_HINTS`` 使「非锁 IO 错误」也被判为 ``locked``
    → ``test_non_lock_io_error_is_fatal``、``test_classify_is_load_bearing`` 变红。
* 把 ``classify_open_error`` 改成「恒 locked」（永远等待）
    → 上两条 + ``test_missing_db_is_immediate_fatal`` 变红。
* 删掉「存在性守卫」，让 ``duckdb.connect`` 对不存在路径建库
    → ``test_missing_db_is_immediate_fatal``（断言库文件未被创建 + rc=6）变红。
* 让 ``should_retry`` 忽略上限（恒 True）
    → ``test_should_retry_boundaries`` 变红。
* ``main`` 无视图层：locked 反而返回 0
    → ``test_main_locked_returns_5`` 变红。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import duckdb
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import tools.preflight_db as pf

#: 实测于本机的**真实锁异常**文本（含应用持有者 PID 与解释器全路径）。
_LOCK_TEXT = (
    'IO Error: Cannot open file "D:\\stock_system re\\data_cache\\stock_system.duckdb": '
    "另一个程序正在使用此文件，进程无法访问。\r\n"
    "\r\n"
    "File is already open in \r\n"
    "C:\\Users\\Administrator\\AppData\\Local\\Programs\\Python\\Python312\\python.exe (PID 8852)"
)


def _mk(text: str) -> RuntimeError:
    """构造一个 str() 即等于 ``text`` 的异常（喂给 classify / extract_holder）。"""
    return RuntimeError(text)


# ───────────────────────── 1. classify_open_error ─────────────────────────

def test_classify_real_lock_text_is_locked():
    """真实锁异常文本（本机实测原文）→ ``locked``。"""
    assert pf.classify_open_error(_mk(_LOCK_TEXT)) == pf.KIND_LOCKED


@pytest.mark.parametrize("hint", [
    "File is already open in C:\\py\\python.exe (PID 1234)",
    "The process cannot access the file because it is being used by another process",
    "IO Error: Could not set lock on file",
    "另一个程序正在使用此文件，进程无法访问。",  # 纯中文，无 PID
])
def test_classify_lock_phrases(hint):
    """四种明确锁措辞各自都要被识别为 ``locked``。"""
    assert pf.classify_open_error(_mk(hint)) == pf.KIND_LOCKED


@pytest.mark.parametrize("text", [
    "IO Error: Cannot open file \"x.duckdb\": The system cannot find the file specified.",
    "Invalid Error: The file \"x.duckdb\" is not a valid DuckDB database file!",
    "PermissionError: [WinError 5] Access is denied",
    "IO Error: disk full while writing",
    "boom",
    "",
])
def test_classify_non_lock_is_fatal(text):
    """非锁原因（缺失/损坏/权限/无关异常）一律 ``fatal``（**不等待**）。"""
    assert pf.classify_open_error(_mk(text)) == pf.KIND_FATAL


def test_non_lock_io_error_is_fatal():
    """判别用例（必做）：一个「不是锁」的 IO 错误不得被判为 ``locked``。

    否则真·库损坏会被静默等待 ``--wait-seconds``（默认 1800s）后仍失败，
    既浪费时间又掩盖真故障。
    """
    non_lock_io = 'IO Error: Could not read from file "D:\\x.duckdb": Input/output error'
    assert pf.classify_open_error(_mk(non_lock_io)) == pf.KIND_FATAL
    assert pf.classify_open_error(_mk(non_lock_io)) != pf.KIND_LOCKED


def test_classify_plain_exception_is_fatal():
    """一个普通 ``Exception`` → ``fatal``。"""
    assert pf.classify_open_error(ValueError("not a db")) == pf.KIND_FATAL


def test_classify_is_load_bearing(monkeypatch):
    """命中必须来自 ``_LOCK_HINTS``：阉掉判据后同一锁文本应漏检（非橡皮图章）。"""
    assert pf.classify_open_error(_mk(_LOCK_TEXT)) == pf.KIND_LOCKED
    monkeypatch.setattr(pf, "_LOCK_HINTS", ())
    assert pf.classify_open_error(_mk(_LOCK_TEXT)) == pf.KIND_FATAL


# ───────────────────────── 2. extract_holder ─────────────────────────

def test_extract_holder_from_real_text():
    """真实锁文本 → 能提出 ``PID 8852``（并带解释器路径）。"""
    holder = pf.extract_holder(_LOCK_TEXT)
    assert holder is not None
    assert "PID 8852" in holder
    assert "python.exe" in holder


def test_extract_holder_without_pid_returns_none():
    """无 PID 的文本 → ``None``（**不编造**占用者）。"""
    assert pf.extract_holder("另一个程序正在使用此文件，进程无法访问。") is None
    assert pf.extract_holder("File is already open") is None
    assert pf.extract_holder("") is None


def test_extract_holder_pid_without_path():
    """只有 PID、没有解释器路径时，仍返回含 PID 的描述（不误返回 None）。"""
    holder = pf.extract_holder("being used by another process (PID 4321)")
    assert holder is not None
    assert "PID 4321" in holder


# ───────────────────────── 3. should_retry ─────────────────────────

def test_should_retry_boundaries():
    """未超时 True；达/超上限 False；``wait_seconds=0`` 恒 False。"""
    assert pf.should_retry(0.0, 1800, 60) is True
    assert pf.should_retry(1799.9, 1800, 60) is True
    assert pf.should_retry(1800.0, 1800, 60) is False   # 刚好到上限
    assert pf.should_retry(1801.0, 1800, 60) is False   # 超过上限
    assert pf.should_retry(0.0, 0, 60) is False         # 不等待
    assert pf.should_retry(999.0, 0, 60) is False


# ───────────────────────── 4. IO 分离：try_open_writable ─────────────────────────

def test_try_open_writable_success_on_temp_db(tmp_path):
    """真实 tmp 小库：可写打开成功 → ``(True, None)``（绝不碰生产库）。"""
    db = tmp_path / "probe.duckdb"
    con = duckdb.connect(str(db))           # 建一个真实的空库
    con.close()
    ok, exc = pf.try_open_writable(db)
    assert ok is True
    assert exc is None


def test_try_open_writable_returns_exception(tmp_path, monkeypatch):
    """打开失败时把真实异常原样带出（供 classify 判定）。"""
    db = tmp_path / "probe.duckdb"
    db.write_bytes(b"")                     # 占位文件即可（connect 被替换）
    monkeypatch.setattr(duckdb, "connect", lambda *a, **k: (_ for _ in ()).throw(_mk(_LOCK_TEXT)))
    ok, exc = pf.try_open_writable(db)
    assert ok is False
    assert exc is not None
    assert pf.classify_open_error(exc) == pf.KIND_LOCKED


# ───────────────────────── 5. main 集成（不碰生产库） ─────────────────────────

def test_main_missing_db_is_immediate_fatal(tmp_path):
    """库文件不存在 → 立即 rc 6，**不等待**，且**绝不创建**该文件。"""
    missing = tmp_path / "nope.duckdb"
    t0 = time.monotonic()
    rc = pf.main(["--db", str(missing), "--wait-seconds", "1800"])
    elapsed = time.monotonic() - t0
    assert rc == pf.EXIT_FATAL == 6
    assert elapsed < 1.0, "致命错误应立即返回，不应等待"
    assert not missing.exists(), "不得因探测而创建库文件"


def test_main_connect_success_returns_0(tmp_path):
    """可写打开成功 → rc 0（用 tmp 临时小库，绝不碰生产库）。"""
    db = tmp_path / "ok.duckdb"
    con = duckdb.connect(str(db))
    con.close()
    assert pf.main(["--db", str(db), "--wait-seconds", "0"]) == pf.EXIT_OK == 0


def test_main_locked_returns_5_without_wait(tmp_path, monkeypatch):
    """抛锁异常 + ``--wait-seconds 0`` → rc 5，且**不等待**（不 sleep）。"""
    db = tmp_path / "locked.duckdb"
    db.write_bytes(b"")                     # 存在性守卫通过；connect 被替换为抛锁异常
    monkeypatch.setattr(duckdb, "connect", lambda *a, **k: (_ for _ in ()).throw(_mk(_LOCK_TEXT)))
    t0 = time.monotonic()
    rc = pf.main(["--db", str(db), "--wait-seconds", "0", "--poll-seconds", "60"])
    elapsed = time.monotonic() - t0
    assert rc == pf.EXIT_LOCKED == 5
    assert elapsed < 1.0, "wait_seconds=0 时应立即判定，不得等待"


def test_main_fatal_error_via_connect_returns_6(tmp_path, monkeypatch):
    """connect 抛「非锁」致命错误 → rc 6，不等待。"""
    db = tmp_path / "corrupt.duckdb"
    db.write_bytes(b"")                     # 存在性守卫通过
    monkeypatch.setattr(
        duckdb, "connect",
        lambda *a, **k: (_ for _ in ()).throw(
            _mk('Invalid Error: The file is not a valid DuckDB database file!')))
    t0 = time.monotonic()
    rc = pf.main(["--db", str(db), "--wait-seconds", "1800", "--poll-seconds", "60"])
    elapsed = time.monotonic() - t0
    assert rc == pf.EXIT_FATAL == 6
    assert elapsed < 1.0, "致命错误应立即返回，不应等待"


def test_main_lock_then_success_self_heals(tmp_path, monkeypatch):
    """第一次锁、第二次成功（模拟用户关掉应用）→ 有界重试后 rc 0（自愈）。"""
    db = tmp_path / "heal.duckdb"
    db.write_bytes(b"")

    class _FakeCon:
        def close(self):
            pass

    calls = {"n": 0}

    def _connect(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise _mk(_LOCK_TEXT)
        return _FakeCon()

    monkeypatch.setattr(duckdb, "connect", _connect)
    rc = pf.main(["--db", str(db), "--wait-seconds", "5", "--poll-seconds", "0"])
    assert rc == pf.EXIT_OK == 0
    assert calls["n"] == 2, "应先失败一次、重试一次成功"


def test_default_db_is_project_db_path():
    """默认库路径应解析到生产库 ``data_cache/stock_system.duckdb``（仅校验路径，不打开）。"""
    default = pf._default_db()
    assert default.name == "stock_system.duckdb"
    assert default.parent.name == "data_cache"


if __name__ == "__main__":       # pragma: no cover - 手动自检入口
    raise SystemExit(pytest.main([__file__, "-v"]))
