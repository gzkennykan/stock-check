"""M0 接线完整性审计（``tools/wiring_audit.py``）自检。

**不连真库**：除 WA-1 的临时 sqlite/duckdb fixture 外，全部只做 AST 静态扫描；
ground-truth 断言明确以 ``checks=("WA-2",)`` 运行，绝不触发 DB。

四道断言（对应设计稿 §4）
------------------------
1. **下界**：扫到的 ``.py`` 数 ≥ FLOOR；表数（用临时库）≥ 21。
2. **种入法（正向）**：临时工作区种入「死函数 / 恒缺省形参 / 空表 / 硬编码常量」四类人造物，
   断言各自命中，且 key **精确等于**种入物 key。
3. **证伪力（反向）**：删掉种入物后不再命中；并 monkeypatch 关掉 import 解析，
   断言旗舰案例**真的从结果消失**（即测试会因该启发式回归而变红）。
4. **白名单守门**：缺 ``reason`` 的条目 → rc=2（而非静默消音）。

⚠️ 本仓 pytest rc 不可信（沙箱拦临时目录清理 → 假 rc=1），权威结论一律走 ``--junitxml``。
"""
from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import tools.wiring_audit as wa  # noqa: E402

_GROUNDTRUTH_PATH = ROOT / "tools" / "wiring_audit_groundtruth.json"
_REPO_WHITELIST = ROOT / "tools" / "wiring_audit_whitelist.json"
_REPO_BASELINE = ROOT / "tools" / "wiring_audit_baseline.json"
# WA-1 的权威 DB 不连；用不存在的路径即可让 WA-1 走 not-run / skipped
_NODB = ROOT / "__no_such_db__.duckdb"

# ── 缓存：避免对整仓库重复扫描 ──
_CACHE: dict[tuple[str, ...], dict] = {}


def _repo_report(checks: tuple[str, ...], whitelist: dict | None = None) -> dict:
    """对真实仓库跑审计（空/自定义白名单），带缓存（不连库）。"""
    if whitelist is None:
        key = (checks, "__empty__")
        if key not in _CACHE:
            _CACHE[key] = wa.run_audit(ROOT, _NODB, checks, wa.empty_whitelist())
        return _CACHE[key]
    return wa.run_audit(ROOT, _NODB, checks, whitelist)


def _load_groundtruth() -> dict:
    return json.loads(_GROUNDTRUTH_PATH.read_text(encoding="utf-8"))


def _gt_key(item: dict) -> str:
    return f"WA-2:{item['file']}:{item['symbol']}"


def _make_duckdb(path: Path, tables: dict[str, bool]) -> None:
    """建一个临时 duckdb；``tables``: 表名 -> 是否有行。锁异常精确识别后 skip。"""
    duckdb = pytest.importorskip("duckdb")
    try:
        con = duckdb.connect(str(path))
    except Exception as exc:  # noqa: BLE001 - 精确识别锁异常后 skip，其余照抛
        if wa._is_lock_error(str(exc)):
            pytest.skip(f"duckdb 被占用，跳过：{exc}")
        raise
    try:
        for name, has_rows in tables.items():
            con.execute(f'create table "{name}" (x integer)')
            if has_rows:
                con.execute(f'insert into "{name}" values (1)')
    finally:
        con.close()


def _write_f1_fixture(tmp_path: Path) -> None:
    """人工造出 F1 的原始形态：两个同名 ``compute_metrics`` 分属不同模块。

    与真实仓库的死代码清单**完全解耦** —— 将来谁复活 data/performance.py 的候选死函数都动不到它。
    - ``mod_a``：5 个位置形参；``call_a`` 传满 5 个（其中一个同名函数被正确“提供”）。
    - ``mod_b``：``benchmark_returns`` 默认 ``None`` 且体内有 ``is not None``；``call_b`` 只传 3 个。
    正确行为：``mod_b`` 的 ``benchmark_returns`` 必须命中，且**不得**把 ``call_a`` 算作其调用点。
    """
    (tmp_path / "mod_a.py").write_text(
        "def compute_metrics(returns, equity_curve, start_value, end_value, trades_result=None):\n"
        "    return start_value\n",
        encoding="utf-8")
    (tmp_path / "mod_b.py").write_text(
        "def compute_metrics(equity, daily_returns, trades, benchmark_returns=None, risk_free_rate=0.03):\n"
        "    if benchmark_returns is not None:\n"
        "        return benchmark_returns\n"
        "    return 0\n",
        encoding="utf-8")
    (tmp_path / "call_a.py").write_text(
        "from mod_a import compute_metrics\n"
        "R = compute_metrics(1, 2, 3, 4, 5)\n",
        encoding="utf-8")
    (tmp_path / "call_b.py").write_text(
        "from mod_b import compute_metrics\n"
        "R = compute_metrics(1, 2, 3)\n",
        encoding="utf-8")


# 合成 fixture 的旗舰 key（与真实仓库无关）
_SYNTH_F1_KEY = "WA-3:mod_b.py:compute_metrics:benchmark_returns"


# ═══════════════════════════ 断言 1：下界 ═══════════════════════════


def test_lower_bound_py_files():
    """扫到的 .py 数 ≥ FLOOR —— 路径写错导致空扫时必然失败。"""
    modules, _ = wa._load_modules(ROOT)
    assert len(modules) >= wa.PY_FILES_FLOOR, (
        f"只扫到 {len(modules)} 个 .py，下界 {wa.PY_FILES_FLOOR}，扫描范围疑似失效")


def test_lower_bound_tables_fixture(tmp_path):
    """表计数逻辑下界：临时库造 25 张表 → 审计须看到 ≥ 21（不碰真库）。"""
    db = tmp_path / "fixture.duckdb"
    _make_duckdb(db, {f"t{i}": (i % 2 == 0) for i in range(25)})
    report = wa.run_audit(tmp_path, db, ("WA-1",), wa.empty_whitelist())
    assert report["WA-1"]["status"] == "ok"
    assert len(report["WA-1"]["tables"]) >= wa.TABLES_FLOOR


# ═══════════════════════════ 断言 2：种入法（正向） ═══════════════════════════


def test_seed_dead_function_hit(tmp_path):
    """种入 0 引用顶层 def → WA-2 命中，key 精确相等。"""
    (tmp_path / "mod.py").write_text(
        "def orphan_zzz():\n    return 1\n", encoding="utf-8")
    report = wa.run_audit(tmp_path, tmp_path / "x.duckdb", ("WA-2",), wa.empty_whitelist())
    keys = {f["key"] for f in report["WA-2"]["findings"]}
    assert "WA-2:mod.py:orphan_zzz" in keys


def test_seed_never_passed_param_hit(tmp_path):
    """种入「默认 None + is not None 分支 + 调用点不传」三件套 → WA-3 命中。"""
    (tmp_path / "defmod.py").write_text(
        "def target_zzz(a=None):\n"
        "    if a is not None:\n"
        "        return a\n"
        "    return 0\n",
        encoding="utf-8")
    (tmp_path / "usemod.py").write_text(
        "from defmod import target_zzz\n"
        "\n"
        "RESULT = target_zzz()\n",
        encoding="utf-8")
    report = wa.run_audit(tmp_path, tmp_path / "x.duckdb", ("WA-3",), wa.empty_whitelist())
    keys = {f["key"] for f in report["WA-3"]["findings"]}
    assert "WA-3:defmod.py:target_zzz:a" in keys


def test_seed_empty_table_hit(tmp_path):
    """种入 0 行表 → WA-1 命中，key 精确相等。"""
    db = tmp_path / "seed.duckdb"
    _make_duckdb(db, {"orphan_tbl": False, "used_tbl": True})
    report = wa.run_audit(tmp_path, db, ("WA-1",), wa.empty_whitelist())
    keys = {f["key"] for f in report["WA-1"]["findings"]}
    assert "WA-1:orphan_tbl" in keys
    assert "WA-1:used_tbl" not in keys


def test_seed_magic_constant_hit(tmp_path):
    """种入硬编码常量 → WA-5 命中，并正确分档（annualize / guard）。"""
    (tmp_path / "config.py").write_text(
        "TRADING_DAYS_PER_YEAR = 252\n", encoding="utf-8")
    (tmp_path / "y.py").write_text(
        "V = 252\n"
        "n = 1\n"
        "G = 1\n"
        "years = max(n / 365.0, 1 / 252)\n",
        encoding="utf-8")
    report = wa.run_audit(tmp_path, tmp_path / "x.duckdb", ("WA-5",), wa.empty_whitelist())
    by_key = {f["key"]: f for f in report["WA-5"]["findings"]}
    assert "WA-5:y.py:1:252" in by_key
    assert by_key["WA-5:y.py:1:252"]["class"] == "annualize"
    assert "WA-5:y.py:4:252" in by_key
    assert by_key["WA-5:y.py:4:252"]["class"] == "guard"


# ═══════════════════════════ 断言 3：证伪力（反向） ═══════════════════════════


def test_seed_dead_function_falsified(tmp_path):
    """删掉种入的死函数后，同一 key 不再命中。"""
    (tmp_path / "mod.py").write_text(
        "def orphan_zzz():\n    return 1\n", encoding="utf-8")
    first = wa.run_audit(tmp_path, tmp_path / "x.duckdb", ("WA-2",), wa.empty_whitelist())
    assert "WA-2:mod.py:orphan_zzz" in {f["key"] for f in first["WA-2"]["findings"]}
    (tmp_path / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    second = wa.run_audit(tmp_path, tmp_path / "x.duckdb", ("WA-2",), wa.empty_whitelist())
    assert "WA-2:mod.py:orphan_zzz" not in {f["key"] for f in second["WA-2"]["findings"]}


def test_seed_never_passed_falsified(tmp_path):
    """调用点补上该实参后，WA-3 不再命中。"""
    (tmp_path / "defmod.py").write_text(
        "def target_zzz(a=None):\n"
        "    if a is not None:\n"
        "        return a\n"
        "    return 0\n",
        encoding="utf-8")
    (tmp_path / "usemod.py").write_text(
        "from defmod import target_zzz\n"
        "\n"
        "RESULT = target_zzz(a=1)\n",
        encoding="utf-8")
    report = wa.run_audit(tmp_path, tmp_path / "x.duckdb", ("WA-3",), wa.empty_whitelist())
    assert "WA-3:defmod.py:target_zzz:a" not in {f["key"] for f in report["WA-3"]["findings"]}


def test_seed_empty_table_falsified(tmp_path):
    """删掉 0 行表后，WA-1 不再命中。"""
    db = tmp_path / "seed.duckdb"
    _make_duckdb(db, {"orphan_tbl": False, "used_tbl": True})
    first = wa.run_audit(tmp_path, db, ("WA-1",), wa.empty_whitelist())
    assert "WA-1:orphan_tbl" in {f["key"] for f in first["WA-1"]["findings"]}
    db.unlink()
    _make_duckdb(db, {"used_tbl": True})
    second = wa.run_audit(tmp_path, db, ("WA-1",), wa.empty_whitelist())
    assert "WA-1:orphan_tbl" not in {f["key"] for f in second["WA-1"]["findings"]}


def test_seed_magic_constant_falsified(tmp_path):
    """常量值不再出现后，WA-5 不再命中。"""
    (tmp_path / "config.py").write_text(
        "TRADING_DAYS_PER_YEAR = 252\n", encoding="utf-8")
    (tmp_path / "y.py").write_text("V = 999\n", encoding="utf-8")
    report = wa.run_audit(tmp_path, tmp_path / "x.duckdb", ("WA-5",), wa.empty_whitelist())
    assert "WA-5:y.py:1:252" not in {f["key"] for f in report["WA-5"]["findings"]}


def test_f1_synthetic_anchor(tmp_path):
    """F1 机制的**常驻锚点**（合成 fixture，与真实仓库死代码清单解耦）。

    人工造「同名函数分属两模块」：mod_b 的 benchmark_returns 必须命中，
    且调用点归属精确（不得把来自 mod_a 的 call_a.py 混进来）。
    这条锚点**不依赖** data/performance.py 的死/活状态，产品演进不会打断它。
    """
    _write_f1_fixture(tmp_path)
    report = wa.run_audit(tmp_path, tmp_path / "x.duckdb", ("WA-3",), wa.empty_whitelist())
    by_key = {f["key"]: f for f in report["WA-3"]["findings"]}
    assert _SYNTH_F1_KEY in by_key
    finding = by_key[_SYNTH_F1_KEY]
    assert finding["level"] == "definitely"
    files = {s["file"] for s in finding["call_sites"]}
    assert "call_b.py" in files
    assert "call_a.py" not in files, "同名不同模块被混池 —— import 解析失效"


def test_import_resolution_is_load_bearing(tmp_path, monkeypatch):
    """证伪力：关掉 import 解析（= 裸名字混池的旧缺陷）→ **合成**旗舰案例真的消失。

    锚点用合成 fixture（``_write_f1_fixture``），**不依赖**真实仓库的死代码清单，
    故「复活真实仓库的候选死函数」这类预期演进不会打断本用例。
    若哪天有人把 import 解析改坏，这条会变红 —— 这正是「测试会红」的证明。
    """
    _write_f1_fixture(tmp_path)

    monkeypatch.setattr(wa, "ENABLE_IMPORT_RESOLUTION", True)
    on = wa.run_audit(tmp_path, tmp_path / "x.duckdb", ("WA-3",), wa.empty_whitelist())
    assert _SYNTH_F1_KEY in {f["key"] for f in on["WA-3"]["findings"]}

    monkeypatch.setattr(wa, "ENABLE_IMPORT_RESOLUTION", False)
    off = wa.run_audit(tmp_path, tmp_path / "x.duckdb", ("WA-3",), wa.empty_whitelist())
    assert _SYNTH_F1_KEY not in {f["key"] for f in off["WA-3"]["findings"]}, (
        "关闭 import 解析后合成旗舰案例竟仍被命中 —— 证伪力失效")


# ═══════════════════════════ 断言 4：白名单守门 ═══════════════════════════


def test_whitelist_missing_reason_raises(tmp_path):
    """缺 reason 的白名单条目 → load_whitelist 抛错（rc=2 的根）。"""
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({
        "dead_function_allow": [{"key": "WA-2:x.py:y"}],  # 无 reason
    }), encoding="utf-8")
    with pytest.raises(wa.AuditConfigError):
        wa.load_whitelist(bad)


def test_whitelist_missing_reason_rc2(tmp_path):
    """经 CLI：缺 reason → rc=2（非静默消音）。"""
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"dead_function_allow": [{"key": "WA-2:x.py:y"}]}),
                   encoding="utf-8")
    rc = wa.main(["--root", str(tmp_path), "--only", "WA-2",
                  "--whitelist", str(bad)])
    assert rc == 2


def test_whitelist_suppresses_finding(tmp_path):
    """带 reason 的白名单条目 → 命中从告警面移出（进 suppressed）。"""
    (tmp_path / "mod.py").write_text(
        "def orphan_zzz():\n    return 1\n", encoding="utf-8")
    wl = wa.empty_whitelist()
    wl["dead_function_allow"] = [{"key": "WA-2:mod.py:orphan_zzz", "reason": "示例"}]
    report = wa.run_audit(tmp_path, tmp_path / "x.duckdb", ("WA-2",), wl)
    findings = {f["key"] for f in report["WA-2"]["findings"]}
    suppressed = {f["key"] for f in report["WA-2"]["suppressed"]}
    assert "WA-2:mod.py:orphan_zzz" not in findings
    assert "WA-2:mod.py:orphan_zzz" in suppressed


def test_repo_whitelist_suppresses_its_entries():
    """真实仓库白名单：每个 dead_function_allow / magic_constant_allow 条目都不在告警面。"""
    wl = wa.load_whitelist(_REPO_WHITELIST)
    r2 = wa.run_audit(ROOT, _NODB, ("WA-2",), wl)
    f2 = {f["key"] for f in r2["WA-2"]["findings"]}
    for entry in wl["dead_function_allow"]:
        assert entry["key"] not in f2
    r5 = wa.run_audit(ROOT, _NODB, ("WA-5",), wl)
    f5 = {f["key"] for f in r5["WA-5"]["findings"]}
    for entry in wl["magic_constant_allow"]:
        assert entry["key"] not in f5


# ═══════════════════════════ ground-truth（真实仓库） ═══════════════════════════


def test_groundtruth_definitely_dead():
    """真实仓库：4 个已知死符号必须在 definitely-dead（用空名单，独立于仓库白名单）。"""
    gt = _load_groundtruth()
    report = _repo_report(("WA-2",))
    keys = {f["key"] for f in report["WA-2"]["findings"]}
    # 🔴 防静默清空：锚点列表被删空 → 下面的循环退化成空操作、WA-2 的牙齿静默失效。
    assert len(gt["definitely_dead_must_include"]) >= 3, (
        "ground-truth 锚点被清空/过少：该测试会退化成空操作，"
        "必须保持真实仓库上的检出锚点（见 wiring_audit_groundtruth.json 的 _doc）")
    for item in gt["definitely_dead_must_include"]:
        # ⚠️ 断言信息里**不得内联符号名**：本文件任何字符串字面量若含该名字，会被 WA-2 的
        # 字符串启发式判为「可能被动态引用」而把符号降级出 definitely-dead → 断言自毁。
        # 故一律用 f-string 从 gt 动态取值（见 test_groundtruth_symbols_are_not_literal_in_this_file）。
        assert _gt_key(item) in keys, (
            f"ground-truth 未命中：{_gt_key(item)}\n"
            f"  若你**有意复活**了该符号（例如修遗留 #4「绩效页 IR 卡恒显 N/A」时接通 "
            f"{item['file']}::{item['symbol']}）—— 这是预期内演进，请同步更新 "
            "tools/wiring_audit_groundtruth.json 的 definitely_dead_must_include，"
            "并把该符号从本组断言的前提里移除。\n"
            "  否则说明 WA-2 的检出能力退化（例如被字符串启发式误降级），应查探测器本身。")
    rng = gt["definitely_dead_count_range"]
    assert rng["min_exclusive"] < len(keys) <= rng["max_inclusive"]


def test_groundtruth_symbols_are_not_literal_in_this_file():
    """反自证伪护栏：本文件不得内联 ground-truth 符号名（否则断言自毁）。

    WA-2 的字符串启发式会把「出现在字符串字面量里的函数名」判为 maybe-dead，
    本文件若内联符号名，就会把被测对象移出 definitely-dead → ground-truth 永远失败。
    """
    src = Path(__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    literals = "\n".join(
        n.value for n in ast.walk(tree)
        if isinstance(n, ast.Constant) and isinstance(n.value, str))
    gt = _load_groundtruth()
    for item in gt["definitely_dead_must_include"]:
        assert item["symbol"] not in literals, (
            f"本测试文件内联了 ground-truth 符号 '{item['symbol']}' —— 会触发 WA-2 字符串"
            "启发式自证伪，请改从 wiring_audit_groundtruth.json 读取或动态拼接")


# ═══════════════════════════ F3 / F1 回归 ═══════════════════════════


def test_not_run_rendering_not_zero():
    """未执行的检查项必须显示 not-run，而不是 0/N。"""
    report = _repo_report(("WA-3",))
    out = wa._render_console(report, [], show_maybe=False)
    assert "[WA-1] not-run (skipped)" in out
    assert "[WA-2] not-run" in out
    assert "[WA-4] not-run (skipped)" in out
    assert "[WA-5] not-run (skipped)" in out
    assert "0 处" not in out and "TRADING_DAYS_PER_YEAR=None" not in out


def _first_call_lineno(path: Path, func_name: str) -> int | None:
    """AST 定位 ``path`` 中名为 ``func_name`` 的调用表达式的首个行号（**抗行号漂移**）。

    写死行号（如 ``("tabs/tab_performance.py", 65)``）一旦源码行数变动就会误报失败、把
    排查引向错误方向，故此处动态求取真实调用点。
    """
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            name = (f.id if isinstance(f, ast.Name)
                    else f.attr if isinstance(f, ast.Attribute) else None)
            if name == func_name:
                return node.lineno
    return None


def test_wa3_flagship_call_sites():
    """真实仓库旗舰案例（**条件式**断言）。

    前提：``data/performance.py`` 的候选死函数当前是 definitely-dead —— 正因如此它体内
    ``:104`` 这个**真正提供** benchmark_returns 的调用点才被排除在 live 之外，旗舰案例
    （``tabs/tab_performance.py:65`` 缺参）才显现。

    关联遗留 #4（绩效页信息比率卡恒显 N/A）：设计稿把该函数列为候选修法，届时它会被复活 →
    ``:104`` 变 live 且 provided → 本旗舰**按设计消失**。那是**预期内演进，不是回归**，
    故此处 *skip* 而非 fail；F1 机制的常驻锚点见 ``test_f1_synthetic_anchor``。
    """
    gt = _load_groundtruth()
    item = next((i for i in gt["definitely_dead_must_include"]
                 if i["file"] == "data/performance.py"), None)
    if item is None:
        pytest.skip(
            "groundtruth 已移除 data/performance.py 条目（该候选死函数按设计复活，"
            "配套已更新 wiring_audit_groundtruth.json）；F1 机制覆盖见 test_f1_synthetic_anchor")
    dead_key = _gt_key(item)
    if dead_key not in {f["key"] for f in _repo_report(("WA-2",))["WA-2"]["findings"]}:
        pytest.skip(
            f"{item['symbol']} 已非死代码：data/performance.py:104 成为提供该实参的 live "
            "调用点，真实仓库旗舰案例按设计消失（关联遗留 #4 绩效页 IR 卡，复活为预期演进非回归）；"
            "F1 机制覆盖见 test_f1_synthetic_anchor / test_import_resolution_is_load_bearing")
    report = _repo_report(("WA-3",))
    by_key = {f["key"]: f for f in report["WA-3"]["findings"]}
    flagship = "WA-3:data/performance.py:compute_metrics:benchmark_returns"
    if flagship not in by_key:
        # M1 交付 A：绩效页信息比率卡接通基准后，**live 调用点** ``tabs/tab_performance.py``
        # 现在显式传 ``benchmark_returns`` → 该形参不再「恒缺省」 → 旗舰案例按设计消失。
        # （注意：本轮修复走的是「补齐 live 调用点」，并**未**复活 data/performance.py 的候选
        # 死函数；故上面的 WA-2 skip 分支不会触发，这里必须再兜一层。）这是预期内演进，非回归：
        # F1 / import-resolution 机制的**常驻锚点**见 test_f1_synthetic_anchor /
        # test_import_resolution_is_load_bearing。
        pytest.skip(
            "真实仓库旗舰案例已按设计消失：tabs/tab_performance.py 的 live 调用点现已提供 "
            "benchmark_returns（M1 交付 A：绩效页 IR 卡接通基准），不再是『恒缺省形参』。")
    finding = by_key[flagship]
    assert finding["level"] == "definitely"
    sites = {(s["file"], s["line"]) for s in finding["call_sites"]}
    # 动态定位 live 调用点行号（**不写死行号**：写死会随 tab_performance.py 行号漂移而误报失败）
    perf_rel = "tabs/tab_performance.py"
    perf_line = _first_call_lineno(ROOT / perf_rel, "compute_metrics")
    assert perf_line is not None, f"{perf_rel} 未找到 compute_metrics 调用表达式"
    assert (perf_rel, perf_line) in sites, (
        f"旗舰 live 调用点应为 {perf_rel}:{perf_line}，实际 sites={sorted(sites)}")
    # 不得把 analysis.metrics.compute_metrics 的调用点混进来。
    # 退化为**文件级**断言（抗行号漂移）：这两个文件不得出现在 sites 的文件集合里。
    site_files = {f for f, _ in sites}
    assert "main.py" not in site_files
    assert "tabs/tab2_compare.py" not in site_files


def test_wa3_no_regression_known_cases():
    """F1 不得回归：compute_sharpe / compute_information_ratio 的 periods 仍在。"""
    keys = {f["key"] for f in _repo_report(("WA-3",))["WA-3"]["findings"]}
    assert "WA-3:analysis/metrics.py:compute_sharpe:periods" in keys
    assert "WA-3:analysis/metrics.py:compute_information_ratio:periods" in keys


def test_wa4_implemented():
    """F4 回归：WA-4 不是空 dict，代理指标有数据。"""
    report = _repo_report(("WA-4",))
    assert report["WA-4"].get("status") == "ok"
    assert "page_header" in report["WA-4"]["components"]
    assert report["WA-4"]["bare_st_calls"].get("dataframe", 0) > 0


def test_wa6_not_implemented_rejected():
    """F8 回归：WA-6 未实现 → 请求它应报错（rc=2），不得静默通过。"""
    with pytest.raises(wa.AuditConfigError):
        wa._parse_checks("WA-6")
    assert "WA-6" in wa.NOT_IMPLEMENTED_CHECKS


def test_wa1_lock_skip(tmp_path, monkeypatch):
    """库被占用（WinError 32 类）→ WA-1 标 SKIPPED，不算 pass 也不算 fail。"""
    duckdb = pytest.importorskip("duckdb")
    db = tmp_path / "locked.duckdb"
    db.write_bytes(b"")  # 只需存在即可让 run_wa1 走到 connect

    def _boom(*args, **kwargs):
        raise IOError("IO Error: Could not set lock on file \"x\": "
                      "Conflicting lock is held ... being used by another process")

    monkeypatch.setattr(duckdb, "connect", _boom)
    out = wa.run_wa1(tmp_path, db, wa.empty_whitelist())
    assert out["status"] == "skipped"
    assert "locked" in out["message"]


def test_baseline_exists_and_meets_floor():
    """F6 回归：基线文件存在且不低于单调下界。"""
    assert _REPO_BASELINE.exists(), "基线文件缺失 → 每次跑都会报全量『新增』"
    data = json.loads(_REPO_BASELINE.read_text(encoding="utf-8"))
    assert len(data["keys"]) >= wa.BASELINE_FLOOR
