# -*- coding: utf-8 -*-
"""M7b 回归护栏 —— 每日链路 4 组守卫（fail-fast / 新鲜度闸门 / slots / 分钟退出码）。

背景
----
M7 把每日链路治好了，但**只有 .bat 编码守卫有测试**；其余 4 项改造（`sync_daily.bat`
逐步快速失败、`gen_daily_orders.py` 新鲜度闸门、slots 覆盖显式化、`sync_minute_daily.py`
空扫描非零退出）全靠人工实测。按本项目验收口径「**回退这个改动，哪个测试会红？**」——
答不出，即**不受守卫保护**。本文件给这 4 项各补上有证伪力的守卫。

分组
----
(a) ``check_sync_daily_text`` —— 纯函数，校验 `sync_daily.bat` 的 fail-fast 结构；
(b) 新鲜度闸门 —— monkeypatch 取数入口，跑**真实** ``gen_daily_orders.main()``；
(c) slots 默认/回退 —— 同一 harness；
(d) ``sync_minute_daily.main()`` 空扫描退出码；
(e) 承重自证 —— 人为改坏 → 必转红（证明上面的校验真的在承重）。

设计要点
--------
* 只 monkeypatch **取数入口**（duckdb / load_names / load_book / OUT_DIR / sys.argv）
  与**台账入口**（settle_pending_orders / reconstruct_positions / compute_cash_balance），
  其余逻辑全部走真实 ``main()``，保证测的是生产代码路径而非副本。
  持仓/现金现已由 DuckDB ``trade_ledger`` 台账提供，不再有 ``portfolio_state.json``。
* 守卫本身不含 DB / 网络：新鲜度与 slots 用例在**库内最新日**过旧时于导入前即返回；
  分钟用例在扫描阶段即返回。
* 证伪力：删守卫 / 换标签 → 文本校验非空；(b) 用「orders 文件集合不变」证明闸门
  **真的拦住了写出**，而不只是返回值变了。
"""
from __future__ import annotations

import contextlib
import io
import sys
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd

import tools.gen_daily_orders as g
import tools.sync_minute_daily as sm
from data.tdx_min_reader import get_vipdoc_path

ROOT = Path(__file__).resolve().parent.parent
SYNC_BAT = ROOT / "sync_daily.bat"

# ─────────────────────── (a) sync_daily.bat fail-fast 文本守卫 ───────────────────────

# 执行步各自的可识别片段（含 M13 新增的 (0) preflight 与 (0.5) db_integrity；
# 不含被 REM 掉的 sync_minute 行）。
# ⚠️ 顺序敏感：fail-fast 承重用例按「第一处 guard 行」删来证伪，故首个片段必须是
# 链路里**第一**个 %PY% 执行步（现为 preflight）。
_STEP_SIGNATURES = (
    "tools\\preflight_db.py",
    # (0.2) 上游 .day 新鲜度：2026-11-30 就是这一步把整链拦下的（等待窗太短），
    # 此前未登记，故「删掉它的 fail-fast 守卫」不会被任何用例发现 —— 补齐。
    "tools\\check_tdx_freshness.py",
    "tools\\check_db_integrity.py",
    "-m data.sync --source tdx",
    "tools\\build_index_daily.py",
    # (2) akshare 补数：2026-10-27 起改为经 run_akshare_step.py 包装。
    # 包装器内部仍返回非零（当日行情不完整时不放行），故 fail-fast 语义不变；
    # 「当日已完整则容忍 akshare 崩溃」这条条件降级由包装器自己负责，见其 docstring。
    "tools\\run_akshare_step.py",
    "tools\\refresh_qfq.py",
    "tools\\sync_fund_flow_snapshot.py",
    "tools\\record_daily_signals.py",
    "tools\\gen_daily_orders.py",
)
_FASTFAIL_LINE = "if errorlevel 1 goto :SYNC_FAIL"
_FAIL_LABEL = ":SYNC_FAIL"

# 🔴 「非阻断步」豁免清单：这些步的下一行**不是** fail-fast 跳转，而是只告警。
# 为什么需要豁免：fail-fast 是默认契约，但**外部 HTTP 步**绝不能阻断整条链路 ——
# 一次数据源抽风就会让 (5)(6) 选股/下单全不跑（本仓历史上正是这么静默坏掉的）。
# 豁免必须**显式登记 + 精确断言其告警行**，否则「忘了写守卫」与「故意不阻断」
# 长得一模一样，守卫会把前者当合法放过（橡皮图章）。
# 值 = 该步执行行的下一行**必须**精确等于的文本。
_NON_BLOCKING_STEPS = {
    "tools\\sync_fund_flow_snapshot.py":
        "if errorlevel 1 echo [WARN] fund_flow snapshot failed "
        "(non-fatal, chain continues)",
}


def check_sync_daily_text(src: str | Path) -> list[str]:
    """校验 `sync_daily.bat` 的逐步快速失败结构，返回问题清单（空 = 合规）。

    接收 ``str``（.bat 已 GBK 解码后的文本）或 ``Path``（按 GBK 读盘）。
    """
    if isinstance(src, Path):
        text = src.read_bytes().decode("gbk")
    else:
        text = src
    lines = [ln.rstrip("\r") for ln in text.split("\n")]
    stripped = [ln.strip() for ln in lines]
    problems: list[str] = []

    # 每个执行步：必须存在，且其**下一行**恰为快速失败跳转。
    # 例外：`_NON_BLOCKING_STEPS` 里的步改为断言「下一行 = 其登记的告警行」。
    for sig in _STEP_SIGNATURES:
        idxs = [i for i, ln in enumerate(lines)
                if ln.lstrip().startswith("%PY%")
                and sig in ln
                and not ln.lstrip().upper().startswith("REM")]
        if not idxs:
            problems.append(f"未找到执行步：{sig}")
            continue
        i = idxs[0]
        nxt = stripped[i + 1] if i + 1 < len(lines) else ""
        expected = _NON_BLOCKING_STEPS.get(sig, _FASTFAIL_LINE)
        if nxt != expected:
            if sig in _NON_BLOCKING_STEPS:
                problems.append(
                    f"非阻断步 {sig} 的下一行应为登记的告警行 '{expected}'，实为 '{nxt}'"
                )
            else:
                problems.append(
                    f"执行步 {sig} 的下一行不是 '{_FASTFAIL_LINE}'，实为 '{nxt}'"
                )

    # :SYNC_FAIL 标签必须存在。
    if _FAIL_LABEL not in stripped:
        problems.append(f"缺少失败标签 {_FAIL_LABEL}")

    # :SYNC 段的 exit /b 0 必须在 :SYNC_FAIL 之前（否则正常流会 fall through 进失败块）。
    try:
        i_ok = stripped.index("exit /b 0")
        i_fail = stripped.index(_FAIL_LABEL)
        if i_ok >= i_fail:
            problems.append("exit /b 0 未出现在 :SYNC_FAIL 之前（正常流会落入失败块）")
    except ValueError:
        problems.append("缺少 exit /b 0 或 :SYNC_FAIL")

    return problems


def test_sync_daily_has_stepwise_failfast():
    """生产 sync_daily.bat 必须满足逐步快速失败结构（含 (0) preflight 全部 + 失败块顺序正确）。"""
    problems = check_sync_daily_text(SYNC_BAT)
    assert problems == [], "sync_daily.bat 结构不合规：\n  " + "\n  ".join(problems)


def test_sync_failfast_detection_is_load_bearing():
    """承重自证：删掉任一守卫行 / 标签后，校验函数必须报警（非橡皮图章）。"""
    text = SYNC_BAT.read_bytes().decode("gbk")
    assert check_sync_daily_text(text) == []

    broken_guard = text.replace(_FASTFAIL_LINE, "REM guard removed", 1)
    assert check_sync_daily_text(broken_guard) != [], "删掉一行守卫后竟未报警！"

    broken_label = text.replace("\r\n" + _FAIL_LABEL + "\r\n", "\r\n", 1)
    assert check_sync_daily_text(broken_label) != [], "删掉 :SYNC_FAIL 标签后竟未报警！"


def test_db_integrity_step_is_guarded_and_load_bearing():
    """M13: 新增的 (0.5) db_integrity 步必须存在、有自己的 fail-fast 守卫，
    且该守卫**承重**（只删掉它的守卫行 → 校验函数必须点名校验步报警）。

    证伪力：若有人把 ``tools\\check_db_integrity.py`` 从 ``_STEP_SIGNATURES``
    里删掉（于是这一步不再被校验），本用例的定点证伪断言会失败 —— 保证新签名
    真正承重，而非橡胶图章。
    """
    text = SYNC_BAT.read_bytes().decode("gbk")
    assert "tools\\check_db_integrity.py" in text, \
        "sync_daily.bat 缺少 (0.5) db_integrity 步"
    assert check_sync_daily_text(text) == []

    # 定点证伪：只删掉 db_integrity 步《下一行》的 fail-fast 守卫。
    # ⚠️ 不能硬编码 `%PY% tools\check_db_integrity.py 2>&1` —— 该步可带可选参数
    #    （如 `--no-bloat-alert`），硬编码字面串会让本用例在合法改动下假红。
    #    改为按「执行步所在行 + 紧随其后的守卫行」定位，只依赖步签名与守卫文本本身。
    lines = text.split("\n")
    idxs = [i for i, ln in enumerate(lines)
            if ln.lstrip().startswith("%PY%")
            and "tools\\check_db_integrity.py" in ln
            and not ln.lstrip().upper().startswith("REM")]
    assert idxs, "未找到 db_integrity 执行步，定点证伪模式失效"
    i = idxs[0]
    assert i + 1 < len(lines), "db_integrity 步之后没有守卫行"
    guard_ln = lines[i + 1].rstrip("\r")
    assert guard_ln == _FASTFAIL_LINE, \
        f"db_integrity 步的下一行不是守卫行，实为 {guard_ln!r}"

    broken_lines = list(lines)
    broken_lines[i + 1] = "REM guard removed"
    broken = "\n".join(broken_lines)
    assert broken != text, "定点证伪未改动任何内容"
    probs = check_sync_daily_text(broken)
    assert any("check_db_integrity" in p for p in probs), probs


# ─────────────────── (a2) (3.5) fund_flow 步：非阻断豁免必须承重 ───────────────────

FUND_FLOW_SIG = "tools\\sync_fund_flow_snapshot.py"


def test_fund_flow_step_exists_after_qfq_and_before_signals():
    """(3.5) 资金流步必须存在，且**顺序**为 (3) refresh_qfq 之后、(5) signals 之前。

    顺序不是审美问题：``fund_flow`` 的归属日取自 ``daily_kline.MAX(trade_date)``，
    即它**依赖 (1)(2) 已把新交易日写库**；早于 (1)(2) 会拿到旧基准日、晚于 (5)
    则当日信号已用旧资金流算完，两边都错。
    """
    text = SYNC_BAT.read_bytes().decode("gbk")
    assert FUND_FLOW_SIG in text, "sync_daily.bat 缺少 (3.5) 资金流步"
    assert check_sync_daily_text(text) == []

    i_qfq = text.index("tools\\refresh_qfq.py")
    i_ff = text.index(FUND_FLOW_SIG)
    i_sig = text.index("tools\\record_daily_signals.py")
    assert i_qfq < i_ff < i_sig, \
        f"资金流步顺序错：qfq={i_qfq} fund_flow={i_ff} signals={i_sig}"


def test_fund_flow_step_is_exempt_from_fastfail_but_declares_warning():
    """豁免承重：该步的下一行必须是**登记的告警行**，而不是 fail-fast 跳转。

    证伪力（双向）：
      * 若有人把告警行删掉/换成 ``goto :SYNC_FAIL`` → 本用例红（豁免登记失效）；
      * 若有人把该步从 ``_NON_BLOCKING_STEPS`` 里删掉 → 主校验会把
        「下一行不是 fail-fast」报为问题 → ``check_sync_daily_text`` 非空 → 也红。
    即「忘了写守卫」与「故意不阻断」不可能再混为一谈。
    """
    text = SYNC_BAT.read_bytes().decode("gbk")
    lines = [ln.rstrip("\r") for ln in text.split("\n")]
    idxs = [i for i, ln in enumerate(lines)
            if ln.lstrip().startswith("%PY%")
            and FUND_FLOW_SIG in ln
            and not ln.lstrip().upper().startswith("REM")]
    assert idxs, "未找到资金流执行步"
    i = idxs[0]
    assert i + 1 < len(lines), "资金流步之后没有告警行"
    actual = lines[i + 1].strip()
    expected = _NON_BLOCKING_STEPS[FUND_FLOW_SIG]
    assert actual == expected, f"资金流步告警行不符，实为 {actual!r}"

    # 该步**不得**是 fail-fast（否则违反「外部 HTTP 不阻断」的设计）
    assert actual != _FASTFAIL_LINE, \
        "资金流步被改成 fail-fast —— 一次同花顺抽风将阻断 (5)(6)"

    # 定点证伪 A：把告警行改回 fail-fast → 校验必须报警
    broken = list(lines)
    broken[i + 1] = _FASTFAIL_LINE
    probs = check_sync_daily_text("\n".join(broken))
    assert any(FUND_FLOW_SIG in p or "告警行" in p for p in probs), probs


def test_nonblocking_exemption_table_is_load_bearing():
    """豁免表本身承重：抽掉登记项后，同一个 .bat 文本必须从「合规」变「不合规」。

    这证明豁免**不是**一个让守卫永远闭嘴的白名单开关 —— 它精确绑定到某一步的
    某一行告警文本；登记项一撤，主校验立刻按 fail-fast 契约报红。
    """
    text = SYNC_BAT.read_bytes().decode("gbk")
    assert check_sync_daily_text(text) == [], "前置：当前 .bat 应当合规"

    saved = _NON_BLOCKING_STEPS.pop(FUND_FLOW_SIG)
    try:
        probs = check_sync_daily_text(text)
    finally:
        _NON_BLOCKING_STEPS[FUND_FLOW_SIG] = saved
    assert probs, "撤掉豁免登记后竟仍判合规 —— 豁免表不承重"
    assert any(FUND_FLOW_SIG in p for p in probs), probs

    # 还原后必须重新合规
    assert check_sync_daily_text(text) == []


# ─────────────────── (a3) (1.5) index_daily 步：顺序 + fail-fast 承重 ───────────────────

INDEX_DAILY_SIG = "tools\\build_index_daily.py"


def test_index_daily_step_exists_after_tdx_and_before_akshare():
    """(1.5) 指数日线离线补齐步必须存在，且**顺序**为 (1) data.sync tdx 之后、
    (2) data.sync akshare 之前；该步 fail-fast，且其守卫**承重**。

    顺序不是审美：index_daily 的 .day 与个股 .day 同源、由通达信客户端一起更新，
    故必须排在 (1) 之后；排在 (2)（联网兜底）之前，保证「本地已有就先离线补齐」。

    证伪力：把该步的下一行守卫改成 REM → check_sync_daily_text 必须点名报红；
    若有人把该签名从 _STEP_SIGNATURES 删掉，本用例的 `in _STEP_SIGNATURES` 断言
    会失败 —— 保证新签名真正承重，而非橡皮图章。
    """
    text = SYNC_BAT.read_bytes().decode("gbk")
    assert INDEX_DAILY_SIG in text, "sync_daily.bat 缺少 (1.5) 指数日线补齐步"
    assert INDEX_DAILY_SIG in _STEP_SIGNATURES, \
        "(1.5) 步未登记进 _STEP_SIGNATURES，守卫不承重"
    assert check_sync_daily_text(text) == []

    # 顺序：tdx < index < akshare（akshare 步已由包装器承载）
    i_tdx = text.index("-m data.sync --source tdx")
    i_idx = text.index(INDEX_DAILY_SIG)
    i_ak = text.index("tools\\run_akshare_step.py")
    assert i_tdx < i_idx < i_ak, \
        f"指数日线步顺序错：tdx={i_tdx} index={i_idx} akshare={i_ak}"

    # 该步必须是 fail-fast（不得进非阻断豁免表）
    assert INDEX_DAILY_SIG not in _NON_BLOCKING_STEPS

    # 定点证伪：只把该步《下一行》守卫改成 REM → 必须点名报红
    lines = text.split("\n")
    idxs = [i for i, ln in enumerate(lines)
            if ln.lstrip().startswith("%PY%")
            and INDEX_DAILY_SIG in ln
            and not ln.lstrip().upper().startswith("REM")]
    assert idxs, "未找到指数日线执行步，定点证伪模式失效"
    i = idxs[0]
    assert i + 1 < len(lines), "指数日线步之后没有守卫行"
    assert lines[i + 1].rstrip("\r") == _FASTFAIL_LINE, \
        f"指数日线步的下一行不是守卫行，实为 {lines[i + 1]!r}"

    broken_lines = list(lines)
    broken_lines[i + 1] = "REM guard removed"
    probs = check_sync_daily_text("\n".join(broken_lines))
    assert any(INDEX_DAILY_SIG in p for p in probs), probs


# ─────────────────────── (b)/(c) 真实 gen_daily_orders.main() harness ───────────────────────

class _FakeConn:
    """鸭子类型的 duckdb 连接：main() 只用到 .close()。"""

    def close(self) -> None:
        pass


def _synthetic_book(today: date, gap: int, n: int = 200, nsym: int = 6) -> dict:
    """合成 book：n 行、nsym 只，**最后一根 K 线 = today - gap 天**。

    最后一日刻意「钉」到 today-gap（而非让 bdate_range 回退到工作日），
    否则 gap 断言会随「今天是周几」漂移。特征计算对日历/工作日不敏感。
    """
    end = pd.Timestamp(today - timedelta(days=gap))
    dates = pd.bdate_range(end=end, periods=n)
    if dates[-1] != end:
        dates = dates[:-1].append(pd.DatetimeIndex([end]))
    book: dict = {}
    for i in range(nsym):
        rng = np.random.default_rng(1000 + i)
        close = np.maximum(10.0 + np.cumsum(rng.normal(0.02, 0.25, n)), 1.0)
        book[f"{i:06d}"] = pd.DataFrame({
            "trade_date": dates,
            "open": close,
            "high": close * 1.02,
            "low": close * 0.98,
            "close": close,
            "volume": rng.uniform(1e6, 5e6, n),
            "factor": 1.0,
        })
    return book


def _patch_data_entry(monkeypatch, tmp_path, *, gap: int):
    """只替换取数入口与台账入口；其余走真实 main()。

    持仓/现金现由 DuckDB ``trade_ledger`` 台账提供（不再有 portfolio_state.json），
    故此处把台账读取函数替换为「空持仓 / 初始现金」，其余逻辑保持真实。
    """
    monkeypatch.setattr(g, "duckdb", SimpleNamespace(connect=lambda *a, **k: _FakeConn()))
    monkeypatch.setattr(g, "load_names", lambda *a, **k: {})
    monkeypatch.setattr(g, "load_book",
                        lambda *a, **k: _synthetic_book(date.today(), gap))
    monkeypatch.setattr(g, "OUT_DIR", tmp_path)
    monkeypatch.setattr(g, "settle_pending_orders", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr(g, "reconstruct_positions", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr(g, "compute_cash_balance", lambda *a, **k: 1_000_000.0)


def _run_orders(monkeypatch, argv: list[str]) -> tuple[int, str]:
    monkeypatch.setattr(sys, "argv", ["gen_daily_orders.py", *argv])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = g.main()
    return rc, buf.getvalue()


def test_freshness_fresh_data_passes(monkeypatch, tmp_path):
    """gap=3（< 默认阈值 10）→ 返回 0，且无 ERROR。"""
    _patch_data_entry(monkeypatch, tmp_path, gap=3)
    rc, out = _run_orders(monkeypatch, ["--top-n", "1"])
    assert rc == 0, out
    assert "ERROR" not in out


def test_freshness_stale_data_rejected_and_writes_nothing(monkeypatch, tmp_path):
    """gap=30（> 默认阈值 10）→ 返回 2、输出 ERROR/距今 30 天，且**不写出任何清单**。"""
    _patch_data_entry(monkeypatch, tmp_path, gap=30)
    before = set(tmp_path.glob("_orders_*.csv"))
    rc, out = _run_orders(monkeypatch, ["--top-n", "1"])
    after = set(tmp_path.glob("_orders_*.csv"))
    assert rc == 2, out
    assert "ERROR" in out and "距今 30 天" in out
    assert after == before, "闸门未拦住：仍然写出了 orders 文件"


def test_freshness_allow_stale_passes_with_warning(monkeypatch, tmp_path):
    """gap=30 + --allow-stale → 返回 0 且输出 WARNING。"""
    _patch_data_entry(monkeypatch, tmp_path, gap=30)
    rc, out = _run_orders(monkeypatch, ["--top-n", "1", "--allow-stale"])
    assert rc == 0, out
    assert "WARNING" in out


def test_freshness_custom_threshold_passes(monkeypatch, tmp_path):
    """gap=30 + --max-stale-days 60 → 返回 0 且无 ERROR（阈值可配）。"""
    _patch_data_entry(monkeypatch, tmp_path, gap=30)
    rc, out = _run_orders(monkeypatch, ["--top-n", "1", "--max-stale-days", "60"])
    assert rc == 0, out
    assert "ERROR" not in out


def test_slots_default_when_not_specified(monkeypatch, tmp_path):
    """不传 --slots → 用默认仓位上限 200（持仓/现金来自台账）。"""
    _patch_data_entry(monkeypatch, tmp_path, gap=1)
    rc, out = _run_orders(monkeypatch, ["--top-n", "1"])
    assert rc == 0, out
    assert "仓位上限 200" in out


def test_slots_cli_value_is_used(monkeypatch, tmp_path):
    """`--slots 137` → 仓位上限 137（CLI 值直接生效）。"""
    _patch_data_entry(monkeypatch, tmp_path, gap=1)
    rc, out = _run_orders(monkeypatch, ["--top-n", "1", "--slots", "137"])
    assert rc == 0, out
    assert "仓位上限 137" in out


def test_slots_illegal_value_falls_back_to_default(monkeypatch, tmp_path):
    """`--slots -5` → 非法值回退默认 200。"""
    _patch_data_entry(monkeypatch, tmp_path, gap=1)
    rc, out = _run_orders(monkeypatch, ["--top-n", "1", "--slots", "-5"])
    assert rc == 0, out
    assert "仓位上限 200" in out


# ─────────────────────── (d) sync_minute_daily 空扫描退出码 ───────────────────────

def test_minute_empty_minline_exits_2(monkeypatch, tmp_path):
    """vipdoc 存在但 minline 下没有 .lc1 → 返回 2（不再静默 return 0）。"""
    empty = tmp_path / "vipdoc"
    empty.mkdir()
    monkeypatch.setattr(sm, "get_vipdoc_path", lambda *a, **k: empty)
    monkeypatch.setattr(sys, "argv", ["sync_minute_daily.py"])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = sm.main()
    assert rc == 2
    assert ".lc1" in buf.getvalue()


def test_minute_missing_vipdoc_exits_1(monkeypatch):
    """vipdoc 目录不存在（get_vipdoc_path 返回 None）→ 返回 1。"""
    monkeypatch.setattr(sm, "get_vipdoc_path", lambda *a, **k: None)
    monkeypatch.setattr(sys, "argv", ["sync_minute_daily.py"])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = sm.main()
    assert rc == 1


def test_real_get_vipdoc_path_nonexistent_returns_none(tmp_path):
    """把「不存在的路径」与「返回 None」钉死：真实 get_vipdoc_path 对缺失路径返回 None。"""
    assert get_vipdoc_path(str(tmp_path / "definitely_missing")) is None


if __name__ == "__main__":       # pragma: no cover - 手动自检入口
    print(check_sync_daily_text(SYNC_BAT) or "<clean>")
