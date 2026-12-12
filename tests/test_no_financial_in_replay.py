"""守卫：**财务数据不得进入历史回放**（财务前视绊线）。

背景（机制已证实、当前为「惰性」）
----------------------------------
``data/fundamental.py::_parse_sina_abstract`` 曾**逐指标各自取最近报告期**，跨季度混用
⇒ 只要把财务列接进「按历史日期回放」的循环，就会产生**前视（look-ahead）**：回放第 D 天
却用到了报告期晚于 D 的财务数据。

但实测确认：**当前全仓所有历史回放入口都不触达财务数据** ——
``data/factors.py::compute_composite_ic_series``（``as_of_dates``）、
``backtest_factor_returns``、``compute_composite_ranking(end_date=)``、
``backtest/`` 全目录、``strategies/`` 全目录，**只消费 ``daily_kline`` 的价量因子**。
唯一用 ``roe``/``gross_margin`` 的是 ``data/factors.py::compute_ambush_score``，它是**当日语境**
（签名**无** ``end_date``/``as_of``），允许保留。

因此本工单**不建 PIT 查询层**（0 消费方 = 会变成「建好了没接上」），而是把它变成**能证伪的绊线**：
将来一旦有人把财务接进回放循环，守卫立即变红，逼人类决策。

三条断言
--------
1. ``test_backtest_and_strategies_reference_no_financial_symbols``（目录级）：
   ``backtest/**`` 与 ``strategies/**`` 中**零**财务符号引用。
2. ``test_factors_replay_entrypoints_reference_no_financial_symbols``（函数级）：
   ``data/factors.py`` 中**签名含 ``end_date``/``as_of``/``as_of_dates`` 形参**的函数体内
   **零**财务符号引用（当日语境的 ``compute_ambush_score`` 无这些形参，故不在管辖内）。
3. ``test_financial_reference_allowlist_is_exact``（清单级）：
   全仓「引用财务符号的 ``.py`` 文件」集合**恰好等于**一个**显式白名单**（见下）。

为什么用 AST、不用纯文本 ``in``
-------------------------------
财务符号（``roe`` 等）在**注释与 docstring** 里大量出现（本文件、``compute_ambush_score`` 的
说明、``backtest/engine.py`` 的历史注释……）。纯文本扫描会**自伤假红**。
故一律 **AST** 匹配 ``Name``/``Attribute``/字符串 ``Constant``，并**剔除 docstring 节点**；
``Name``/``Attribute`` 用**精确相等**（不用子串），避免 ``broad``/``throe`` 之类误报。
参考范式：``tests/test_root_level_script_paths.py``（AST）、
``tests/test_sharpe_no_direct_analyzer.py``（去注释）。

⚠️ 关于白名单：**有意的摩擦，不要消音**
---------------------------------------
断言 3 用 ``==``（而非 ``>=``/``issubset``）是**故意**的：任何**新增**文件一旦引用财务符号，
即使只是加了个 ``df["roe"]``，测试也立刻变红，从而**逼人类确认**「这是否是财务前视的第一块砖」。
若确实合法（如新增一个当日语境的分析页），请把文件**显式**加进
``_FINANCIAL_REFERENCING_ALLOWLIST`` 并留下理由 —— **绝不要**把它改成 ``>=`` / ``issubset`` /
``issuperset`` / 忽略 ``extra`` 来「消音」，那等于拆掉这道绊线。
"""
from __future__ import annotations

import ast
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent

# 财务符号全集（三条断言共用）。这些标识符一旦出现在「历史回放」语境即为前视风险。
FINANCIAL_SYMBOLS = frozenset({
    "roe",
    "roa",
    "gross_margin",
    "net_margin",
    "revenue_yoy",
    "profit_yoy",
    "debt_ratio",
    "announce_date",
    "report_period",
    "financial_data",
    "stock_profitability",
    "fetch_financial_indicators",
    "_fetch_profitability_data",
})

# 触发「历史回放」语义的形参名：签名含其一 = 该函数按历史日期点回放。
_REPLAY_PARAM_NAMES = frozenset({"end_date", "as_of", "as_of_dates"})

# 扫描时排除的目录（第三方 / 缓存 / 工作区）。
_SKIP_DIRS = frozenset({
    ".git", "__pycache__", ".workbuddy", ".venv", "venv",
    "node_modules", ".idea", ".pytest_cache",
})

# 显式白名单：当前**合法**引用财务符号的 .py 文件全集（AST 口径，实测生成）。
# 改动本集合 = 明确记录一次「谁在碰财务数据」的人类决策，请勿用集合运算放宽比较。
_FINANCIAL_REFERENCING_ALLOWLIST = frozenset({
    # --- 财务数据生产者 / 存储层 ---
    "data/fundamental.py",        # _parse_sina_abstract 等取数/解析
    "data/database.py",           # stock_profitability 表读写、financial_data 落库
    "data/screener.py",           # _fetch_profitability_data 选股当日语境
    "data/factors.py",            # compute_ambush_score 的质量档（当日语境，允许）
    "data/margin.py",             # 融资融券相关列
    "data/margin_official.py",    # 交易所官方两融源（替代 2026-11-05 停更的金十源）。
                                  # 命中的 `net_margin` 是 **margin_data 业务列**（融资净额，元），
                                  # 因两接口均无「融资偿还额」而如实置 None —— 与财务指标
                                  # 「净利率(net_margin, %)」同名但语义无关；同 data/margin.py
                                  # 与 tests/test_margin_data_register_cleanup.py 的既有先例。
                                  # 2026-11-24 补登记（此前该文件未提交，守卫长期红）。
    "data/llm_analysis.py",       # 财务指标拼进 LLM 提示
    # --- 展示 / 入口 ---
    "tabs/tab13_fundamental.py",
    "tabs/tab_ai.py",
    "tabs/tab_screener.py",
    "tabs/tab_workflow.py",
    "scheduler.py",
    "warmup.py",
    "tools/check_data_freshness.py",
    "tools/backfill_announce_dates.py",     # 同事 ①-2：announce_date 回填工具（合法运维脚本，非回放）
    # --- 测试（含本守卫自身：其 FINANCIAL_SYMBOLS 字面量即引用） ---
    "tests/test_profitability_column_mapping.py",
    "tests/test_profitability_db_contract.py",
    "tests/test_financial_schema_pit.py",   # 同事 ①-1：财务表 PIT 披露日守卫（合法测试）
    "tests/test_fundamental_pit.py",        # 同事 ①-2：单期锚定 + 披露日降级的纯函数回归（合法测试）
    "tests/test_margin_data_register_cleanup.py",  # M15-A：insert_margin_data 注册异常安全单测（内存库，非回放；net_margin 为 margin_data 业务列）
    "tests/test_data_freshness.py",       # 缺口审计的 TableSpec 字面量（test_gaps_skip_non_daily_category
                                          # 用 financial_data/periodic 验证「季度表不参与缺口审计」，
                                          # 只比表名与分类，不读财务数值、不进回放）。2026-11-17 补登记。
    "tests/test_no_financial_in_replay.py",
})


def _docstring_ids(root: ast.AST) -> set[int]:
    """返回模块/类/函数**首语句**为字符串常量（docstring）的那些 ``Constant`` 节点 id 集合。"""
    ids: set[int] = set()
    for node in ast.walk(root):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if not body:
                continue
            first = body[0]
            if (isinstance(first, ast.Expr)
                    and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)):
                ids.add(id(first.value))
    return ids


def _financial_hits(root: ast.AST) -> list[tuple[str, int]]:
    """返回 ``root`` 子树里命中的 ``(符号, 行号)``。

    只认 ``Name.id`` / ``Attribute.attr`` / 字符串 ``Constant.value``（精确相等），
    并**剔除 docstring** 节点；注释本就不进 AST，天然不参与。
    """
    doc = _docstring_ids(root)
    hits: list[tuple[str, int]] = []
    for node in ast.walk(root):
        if isinstance(node, ast.Name):
            sym = node.id
        elif isinstance(node, ast.Attribute):
            sym = node.attr
        elif (isinstance(node, ast.Constant)
              and isinstance(node.value, str)
              and id(node) not in doc):
            sym = node.value
        else:
            continue
        if sym in FINANCIAL_SYMBOLS:
            hits.append((sym, node.lineno))
    return hits


def _parse(path: Path) -> ast.Module | None:
    """读取并解析 ``.py``；无法解码/语法错误时返回 ``None``（守卫不因单文件崩掉）。"""
    try:
        src = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return None
    try:
        return ast.parse(src)
    except SyntaxError:
        return None


def _repo_py_files() -> list[Path]:
    """全仓待扫 ``.py``（排除 ``_SKIP_DIRS``）。"""
    files = [
        p for p in _ROOT.rglob("*.py")
        if not any(part in _SKIP_DIRS for part in p.parts)
    ]
    return sorted(files)


def _rel(path: Path) -> str:
    return path.relative_to(_ROOT).as_posix()


# ---------------------------------------------------------------------------
# 断言 1：目录级 —— backtest/ 与 strategies/ 零财务引用
# ---------------------------------------------------------------------------
def test_backtest_and_strategies_reference_no_financial_symbols():
    """历史回放目录（``backtest/``、``strategies/``）不得引用任何财务符号。"""
    targets: list[Path] = []
    for sub in ("backtest", "strategies"):
        targets.extend(sorted((_ROOT / sub).rglob("*.py")))
    assert len(targets) >= 20, (
        f"回放目录仅扫到 {len(targets)} 个 .py（应 ≥20），疑似路径漂移或 rglob 失效"
    )

    offenders: list[str] = []
    for p in targets:
        tree = _parse(p)
        if tree is None:
            continue
        offenders.extend(f"{_rel(p)}:{ln} ({sym})" for sym, ln in _financial_hits(tree))

    assert not offenders, (
        "历史回放目录出现财务符号引用 —— 财务前视风险！\n  "
        + "\n  ".join(offenders)
        + "\n回放只能消费 daily_kline 的价量因子；财务数据须走 PIT 且经人类决策。"
    )


# ---------------------------------------------------------------------------
# 断言 2：函数级 —— factors.py 中回放入口函数零财务引用
# ---------------------------------------------------------------------------
def test_factors_replay_entrypoints_reference_no_financial_symbols():
    """``data/factors.py`` 里签名含 end_date/as_of/as_of_dates 的函数体不得引用财务符号。"""
    tree = _parse(_ROOT / "data" / "factors.py")
    assert tree is not None, "无法解析 data/factors.py"

    matched: list[str] = []
    offenders: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        args = node.args
        names = {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
        if args.vararg:
            names.add(args.vararg.arg)
        if args.kwarg:
            names.add(args.kwarg.arg)
        if not (names & _REPLAY_PARAM_NAMES):
            continue
        matched.append(node.name)
        offenders.extend(f"{node.name}:{ln} ({sym})" for sym, ln in _financial_hits(node))

    # 防止「签名被改掉 → 函数静默逃出管辖」的假绿。
    for required in ("compute_composite_ranking", "compute_composite_ic_series"):
        assert required in matched, (
            f"{required} 不再带 end_date/as_of 形参？其已逃出本守卫管辖，请确认是否回归。"
        )
    assert not offenders, (
        "data/factors.py 的回放入口函数体内出现财务符号引用 —— 财务前视风险！\n  "
        + "\n  ".join(offenders)
    )


# ---------------------------------------------------------------------------
# 断言 3：清单级 —— 引用财务符号的文件集合必须恰好等于显式白名单
# ---------------------------------------------------------------------------
def test_financial_reference_allowlist_is_exact():
    """全仓引用财务符号的 ``.py`` 文件集合必须**恰好**等于白名单（新增即红）。"""
    actual: set[str] = set()
    scanned = 0
    for p in _repo_py_files():
        scanned += 1
        tree = _parse(p)
        if tree is None:
            continue
        if _financial_hits(tree):
            actual.add(_rel(p))

    assert scanned >= 150, f"守卫仅扫到 {scanned} 个 .py（应 ≥150），疑似扫描范围漂移"

    extra = sorted(actual - _FINANCIAL_REFERENCING_ALLOWLIST)
    missing = sorted(_FINANCIAL_REFERENCING_ALLOWLIST - actual)
    assert actual == _FINANCIAL_REFERENCING_ALLOWLIST, (
        "财务符号引用清单漂移（⚠️ 这是有意的摩擦，勿改成 >=/issubset 消音）：\n"
        f"  新增引用但不在白名单（须人类确认）：{extra}\n"
        f"  白名单已过时（文件已不再引用）：{missing}\n"
        "若确属合法，请把文件**显式**加进 _FINANCIAL_REFERENCING_ALLOWLIST 并写明理由。"
    )


# ---------------------------------------------------------------------------
# 断言 4：守卫自身的证伪力（在内存/临时目录验证，不碰生产文件）
# ---------------------------------------------------------------------------
def test_guard_has_falsification_power():
    """注入引用必须被检出；注释/docstring/子串必须不误报。"""
    must_flag = {
        "attribute": "x = stock.roe\n",
        "bare_name": "roe = compute()\n",
        "string_key": 'v = df["gross_margin"]\n',
        "dict_get": 'v = df.get("report_period")\n',
        "fstring": 'print(f"{net_margin}")\n',
        "financial_data": "fd = financial_data(code)\n",
        "profitability": "d = fetch_financial_indicators(code)\n",
        "private_profitability": "d = _fetch_profitability_data(codes)\n",
    }
    for name, src in must_flag.items():
        assert _financial_hits(ast.parse(src)), f"守卫失能：{name} 未被检出"

    must_not_flag = {
        "comment": "# 历史：这里曾用 roe / gross_margin / net_margin\nx = 1\n",
        "module_docstring": '"""提及 roe、report_period 的说明。"""\nx = 1\n',
        "function_docstring": 'def f():\n    """docstring 里的 roe 不算引用"""\n    return 1\n',
        "substring_only": "hero = 1\nthroe = 2\nbroad = 3\n",  # 含 roe/roa 的**子串**，非标识符
        "unrelated": "return_rate = 0.1\nreport = {}\n",
    }
    for name, src in must_not_flag.items():
        assert not _financial_hits(ast.parse(src)), f"误报：{name} 被判为财务引用"
