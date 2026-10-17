"""东财资金流回补工具 ``tools/backfill_fund_flow_em.py`` 的可证伪测试。

本文件**不联网、不碰生产库**：每个用例都在 ``tmp_path`` 下自建**合成小库**，
取数函数用**注入的假函数**（``fetch_fn``），绝不真调 akshare、绝不开生产库。

🔴 证伪力映射（把被测实现改坏，下列断言必变红）
------------------------------------------------
* 让 ``should_trip_breaker`` 永远返回 ``False``（熔断失效）
    → ``test_breaker_stops_after_threshold`` 变红（跑完全部而非提前停）。
* 让 ``filter_new_rows`` 原样返回入参（断点续跑失效）
    → ``test_resume_skips_existing`` 变红（写入行数虚高）。
* 让 ``run_backfill`` 无视 ``dry_run`` 仍然写库
    → ``test_dry_run_writes_nothing`` 变红（库内出现行）。
* 让 ``normalize_em_frame`` 不重命名列 / 不做类型转换
    → ``test_normalize_maps_and_sorts`` 变红。
* 让 ``select_symbols`` 忽略 ``--symbols`` 而用 df
    → ``test_select_symbols_prefers_explicit`` 变红。
* 把 ``run_backfill`` 的退出码恒设为 0
    → ``test_partial_failure_returns_4`` / ``test_breaker_returns_5`` 变红。
"""
from __future__ import annotations

import sys
from pathlib import Path

import duckdb
import pandas as pd
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import tools.backfill_fund_flow_em as bf


# ───────────────────────── 假数据 / 假取数函数 ─────────────────────────

def _fake_raw(symbol: str, dates: list[str]) -> pd.DataFrame:
    """构造一份「东财原始表」形状的假数据（列名与 akshare 现网一致）。"""
    return pd.DataFrame({
        "日期": dates,
        "收盘价": [10.0 + i for i in range(len(dates))],
        "涨跌幅": [1.0] * len(dates),
        "主力净流入-净额": [1e6] * len(dates),
        "主力净流入-净占比": [5.0] * len(dates),
        "超大单净流入-净额": [3e5] * len(dates),
        "超大单净流入-净占比": [1.5] * len(dates),
        "大单净流入-净额": [2e5] * len(dates),
        "大单净流入-净占比": [1.0] * len(dates),
        "中单净流入-净额": [-1e5] * len(dates),
        "中单净流入-净占比": [-0.5] * len(dates),
        "小单净流入-净额": [-2e5] * len(dates),
        "小单净流入-净占比": [-1.0] * len(dates),
    })


def _make_fake_fetch(table: dict[str, list[str]]):
    """按 symbol 返回预设日期行的假取数函数；未知 symbol 抛异常。"""
    def _fetch(symbol: str) -> pd.DataFrame:
        if symbol not in table:
            raise RuntimeError(f"fake fetch: unknown {symbol}")
        return _fake_raw(symbol, table[symbol])
    return _fetch


def _make_conn(tmp_path) -> duckdb.DuckDBPyConnection:
    """在 tmp_path 建一个含 fund_flow_daily_em 的合成小库（绝不碰生产库）。"""
    con = duckdb.connect(str(tmp_path / "synth.duckdb"))
    con.execute("""
        CREATE TABLE fund_flow_daily_em (
            symbol      VARCHAR(10)   NOT NULL,
            trade_date  DATE          NOT NULL,
            close       DOUBLE,
            pct_change  DOUBLE,
            main_net    DOUBLE,
            xl_net      DOUBLE,
            l_net       DOUBLE,
            m_net       DOUBLE,
            s_net       DOUBLE,
            updated_at  TIMESTAMP     DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (symbol, trade_date)
        )
    """)
    return con


def _count(con) -> int:
    return con.execute("SELECT COUNT(*) FROM fund_flow_daily_em").fetchone()[0]


# ───────────────────────── 1. 纯函数 ─────────────────────────

def test_normalize_maps_and_sorts():
    """列名映射到落库形状、按日期升序、symbol 补零到 6 位。"""
    raw = _fake_raw("1", ["2026-01-03", "2026-01-01", "2026-01-02"])
    df = bf.normalize_em_frame(raw, "1")
    assert list(df.columns) == bf._INSERT_COLS
    assert df["symbol"].iloc[0] == "000001"
    assert list(df["trade_date"]) == ["2026-01-01", "2026-01-02", "2026-01-03"]
    assert df["main_net"].iloc[0] == pytest.approx(1e6)


def test_normalize_empty_returns_empty_with_cols():
    """空 / None 输入 → 空表但列齐全（调用方按失败处理）。"""
    df = bf.normalize_em_frame(None, "000001")
    assert df.empty and list(df.columns) == bf._INSERT_COLS
    df2 = bf.normalize_em_frame(pd.DataFrame(), "000001")
    assert df2.empty


def test_select_symbols_prefers_explicit():
    """--symbols 非空时优先，忽略 df 与 limit。"""
    universe = pd.DataFrame({"symbol": ["000002", "000003"]})
    assert bf.select_symbols(universe, "1, 600519", 1) == ["000001", "600519"]


def test_select_symbols_limit():
    """--symbols 空时取前 N 只。"""
    universe = pd.DataFrame({"symbol": ["000001", "000002", "000003"]})
    assert bf.select_symbols(universe, "", 2) == ["000001", "000002"]
    assert bf.select_symbols(universe, "", 0) == ["000001", "000002", "000003"]


def test_filter_new_rows_drops_existing():
    """断点续跑：已在库的 (symbol, trade_date) 被剔除。"""
    df = bf.normalize_em_frame(_fake_raw("000001", ["2026-01-01", "2026-01-02"]), "000001")
    fresh = bf.filter_new_rows(df, {"2026-01-01"})
    assert list(fresh["trade_date"]) == ["2026-01-02"]


def test_should_trip_breaker_boundaries():
    """熔断阈值边界：达到即触发；threshold<=0 禁用。"""
    assert bf.should_trip_breaker(4, 5) is False
    assert bf.should_trip_breaker(5, 5) is True
    assert bf.should_trip_breaker(99, 5) is True
    assert bf.should_trip_breaker(10, 0) is False


# ───────────────────────── 2. run_backfill 集成（合成库 + 假取数） ─────────────────────────

def test_normal_backfill_writes(tmp_path):
    """正常回补：取数 → 写库，行数与退出码正确。"""
    con = _make_conn(tmp_path)
    fetch = _make_fake_fetch({"000001": ["2026-01-01", "2026-01-02"]})
    res = bf.run_backfill(con, ["000001"], fetch_fn=fetch, retries=1, sleep=0,
                          break_after=5, progress_every=0)
    assert res["done"] == 1 and res["failed"] == 0
    assert res["written_rows"] == 2
    assert res["retcode"] == bf.EXIT_OK
    assert _count(con) == 2
    con.close()


def test_resume_skips_existing(tmp_path):
    """断点续跑：第二遍跑同一股，全部被跳过、零写入。"""
    con = _make_conn(tmp_path)
    fetch = _make_fake_fetch({"000001": ["2026-01-01", "2026-01-02"]})
    bf.run_backfill(con, ["000001"], fetch_fn=fetch, retries=1, sleep=0,
                    break_after=5, progress_every=0)
    res2 = bf.run_backfill(con, ["000001"], fetch_fn=fetch, retries=1, sleep=0,
                           break_after=5, progress_every=0)
    assert res2["skipped"] == 1 and res2["done"] == 0
    assert res2["written_rows"] == 0
    assert _count(con) == 2           # 未新增（幂等）
    con.close()


def test_breaker_stops_after_threshold(tmp_path):
    """连续失败熔断：阈值 2、5 只全不存在 → 第 2 只失败即停，后 3 只未跑。"""
    con = _make_conn(tmp_path)
    fetch = _make_fake_fetch({})      # 所有 symbol 都抛错
    symbols = ["000001", "000002", "000003", "000004", "000005"]
    res = bf.run_backfill(con, symbols, fetch_fn=fetch, retries=1, sleep=0,
                          break_after=2, progress_every=0)
    assert res["tripped"] is True
    assert res["failed"] == 2         # 只失败 2 次就熔断，而非 5 次
    assert res["retcode"] == bf.EXIT_BREAKER
    assert len(res["failures"]) == 2
    con.close()


def test_breaker_recovery_resets_counter(tmp_path):
    """熔断计数器在成功时归零：fail, ok, fail 不触发阈值 2。"""
    con = _make_conn(tmp_path)
    fetch = _make_fake_fetch({"000002": ["2026-01-01"]})   # 只有 000002 成功
    symbols = ["000001", "000002", "000003"]               # fail, ok, fail
    res = bf.run_backfill(con, symbols, fetch_fn=fetch, retries=1, sleep=0,
                          break_after=2, progress_every=0)
    assert res["tripped"] is False
    assert res["failed"] == 2 and res["done"] == 1
    assert res["retcode"] == bf.EXIT_PARTIAL
    con.close()


def test_dry_run_writes_nothing(tmp_path):
    """--dry-run 不写库：库仍为空，但统计计入 done/written_rows。"""
    con = _make_conn(tmp_path)
    fetch = _make_fake_fetch({"000001": ["2026-01-01", "2026-01-02"]})
    res = bf.run_backfill(con, ["000001"], fetch_fn=fetch, retries=1, sleep=0,
                          dry_run=True, break_after=5, progress_every=0)
    assert res["done"] == 1 and res["written_rows"] == 2
    assert _count(con) == 0           # 库内无任何行
    con.close()


def test_partial_failure_returns_4(tmp_path):
    """部分失败：有成功有失败且未熔断 → 退出码 4。"""
    con = _make_conn(tmp_path)
    fetch = _make_fake_fetch({"000002": ["2026-01-01"]})
    symbols = ["000001", "000002"]    # 1 失败 1 成功；break_after 高不触发
    res = bf.run_backfill(con, symbols, fetch_fn=fetch, retries=1, sleep=0,
                          break_after=99, progress_every=0)
    assert res["tripped"] is False
    assert res["retcode"] == bf.EXIT_PARTIAL
    assert res["failed"] == 1 and res["done"] == 1
    con.close()


def test_retry_exhausts(tmp_path):
    """重试耗尽：retries=3 时同一 symbol 被调 3 次后判失败。"""
    con = _make_conn(tmp_path)
    calls = {"n": 0}

    def _always_fail(symbol):
        calls["n"] += 1
        raise RuntimeError("boom")

    res = bf.run_backfill(con, ["000001"], fetch_fn=_always_fail, retries=3, sleep=0,
                          break_after=99, progress_every=0)
    assert calls["n"] == 3
    assert res["failed"] == 1 and res["done"] == 0
    con.close()


def test_retry_recovers_after_transient_failure(tmp_path):
    """瞬时失败后重试成功：第 1 次抛错、第 2 次返回数据 → 判成功。"""
    con = _make_conn(tmp_path)
    state = {"n": 0}

    def _flaky(symbol):
        state["n"] += 1
        if state["n"] == 1:
            raise ConnectionError("transient")
        return _fake_raw(symbol, ["2026-01-01"])

    res = bf.run_backfill(con, ["000001"], fetch_fn=_flaky, retries=3, sleep=0,
                          break_after=5, progress_every=0)
    assert res["done"] == 1 and res["failed"] == 0
    assert _count(con) == 1
    con.close()


# ───────────────────── CLI 参数契约（M20） ─────────────────────

def test_cli_rejects_zero_limit_and_hints_all(capsys):
    """🔴 承重用例：``--limit 0`` 必须被拒，且错误提示要指引 ``--all``。

    背景：``--limit`` 的 help 与 ``select_symbols`` 的 docstring 都写着「0=全部」，
    但 ``main()`` 明确 ``limit <= 0 → EXIT_ENV``；旧 runbook 据此写了
    ``--limit 0`` 跑全量，**实测 rc=2 根本跑不起来**。现在改为显式 ``--all``。

    证伪点：去掉 ``and not args.all`` 或 ``args.limit <= 0`` 判断 → 本用例红。
    """
    rc = bf.main(["--limit", "0"])
    assert rc == bf.EXIT_ENV, f"--limit 0 竟被接受（rc={rc}），会误跑 2~3 小时全量"
    err = capsys.readouterr().err
    assert "--all" in err, f"错误提示未指引 --all：{err!r}"


def test_cli_all_flag_selects_full_universe(tmp_path, monkeypatch):
    """``--all`` 必须把**股票清单全部**交给 run_backfill（不是空、也不是前 N 只）。

    证伪点：把 ``0 if args.all else args.limit`` 改回 ``args.limit`` → 传进去 0 只 → 红。
    """
    db = tmp_path / "x.duckdb"
    duckdb.connect(str(db)).close()

    universe = pd.DataFrame({"symbol": ["000001", "000002", "600000"]})
    captured: dict = {}

    class _Conn:
        def close(self):
            pass

    monkeypatch.setattr(bf, "_default_db", lambda: db)
    monkeypatch.setattr(bf, "_load_symbol_universe", lambda: universe)
    monkeypatch.setattr(duckdb, "connect", lambda *a, **k: _Conn())
    monkeypatch.setattr("data.database._ensure_tables", lambda con: None)

    def _fake_run(con, symbols, **kw):
        captured["symbols"] = list(symbols)
        return {"done": len(symbols), "skipped": 0, "failed": 0,
                "written_rows": 0, "retcode": 0}

    monkeypatch.setattr(bf, "run_backfill", _fake_run)

    rc = bf.main(["--all"])
    assert rc == 0
    assert captured["symbols"] == ["000001", "000002", "600000"], (
        f"--all 未选中全部股票：{captured.get('symbols')}")


def test_cli_rejects_all_combined_with_limit(capsys):
    """``--all`` 与 ``--limit`` 同时给 → 用法错误（不静默按其中一个执行）。

    证伪点：删掉互斥校验 → 本用例红（会按 limit 只跑 2 只，却让人以为跑了全量）。
    """
    rc = bf.main(["--all", "--limit", "2"])
    assert rc == bf.EXIT_ENV
    assert "不能与" in capsys.readouterr().err


# ───────────────────── 输出编码（M21） ─────────────────────

class _FakeStream:
    """最小 stdout 替身：记录 reconfigure 调用。"""

    def __init__(self, tty: bool):
        self._tty = tty
        self.calls: list[dict] = []

    def isatty(self) -> bool:
        return self._tty

    def reconfigure(self, **kw) -> None:
        self.calls.append(kw)


def test_reconfigure_stdout_keeps_console_encoding_on_tty(monkeypatch):
    """🔴 承重用例：交互终端下**不得**强改 UTF-8。

    Windows cmd 代码页 936，把 UTF-8 字节写进去会变成「鐩�鏍囧簱」乱码
    （2026-10-17 双击 bat 实测）。证伪点：无条件 reconfigure(utf-8) → 红。
    """
    out, err = _FakeStream(True), _FakeStream(True)
    monkeypatch.setattr(bf.sys, "stdout", out)
    monkeypatch.setattr(bf.sys, "stderr", err)

    bf._reconfigure_stdout()

    assert out.calls == [] and err.calls == [], (
        f"终端下强改编码（会在 GBK 控制台乱码）：{out.calls}")


def test_reconfigure_stdout_forces_utf8_when_redirected(monkeypatch):
    """重定向/管道（非终端）时仍强制 UTF-8，保证日志文件可读。"""
    out, err = _FakeStream(False), _FakeStream(False)
    monkeypatch.setattr(bf.sys, "stdout", out)
    monkeypatch.setattr(bf.sys, "stderr", err)

    bf._reconfigure_stdout()

    assert out.calls and out.calls[0].get("encoding") == "utf-8"
    assert err.calls and err.calls[0].get("encoding") == "utf-8"
