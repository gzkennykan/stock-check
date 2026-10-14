"""M1 回归护栏 —— 「行业回测按 as-of 取成分」防回退守卫（③-3）。

背景（唯一的真实行业前视点）
---------------------------
量化工具箱 → 批量回测（`tabs/tab16_advanced.py::_render_batch_backtest`）
→ `data/batch_backtest.py::run_industry_backtest`
→ `data/industry_db.py::get_industry_stocks_from_db`。

修复前：只按「今天的成分」取一次股票池，`start`/`end` 只喂 K 线，
历史区间回测被「成分漂移 + 幸存者偏差」污染。

修复：`run_industry_backtest` 增 `as_of` 参数并透传给
`get_industry_stocks_from_db(industry_name, as_of=as_of)`，
UI 侧传「回测起始日」= `start.strftime("%Y-%m-%d")`。

三条守卫
--------
1. **AST（调用点）**：`tabs/tab16_advanced.py` 对 `run_industry_backtest(...)` 的调用
   必须含 `as_of=` 关键字实参（且不是恒 `None`）。
2. **AST（透传）**：`data/batch_backtest.py::run_industry_backtest` 函数体内，
   对 `get_industry_stocks_from_db` 的调用必须把 `as_of` 传下去。
3. **行为（monkeypatch，不联网/不连库）**：捕获 `get_industry_stocks_from_db` 的入参，
   断言收到的 `as_of` 等于传入值；`as_of=None` 与默认（不传）也必须跑通（向后兼容）。

本文件自带「证伪力」用例（tmp 文件造坏样例 → 检测器必红），
另见 M1 交付报告里 Lead 实测的「改坏 → 红 → 字节还原 → 绿 + sha256 一致」流程。
"""
import ast
import sys
from pathlib import Path

import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

TAB16 = _ROOT / "tabs" / "tab16_advanced.py"
BATCH = _ROOT / "data" / "batch_backtest.py"


# ══════════════════════ AST 工具 ══════════════════════

def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _calls_named(node: ast.AST, name: str) -> list[ast.Call]:
    """收集被调用名为 ``name`` 的 Call 节点（支持 `f(...)` 与 `mod.f(...)`）。"""
    out: list[ast.Call] = []
    for n in ast.walk(node):
        if not isinstance(n, ast.Call):
            continue
        f = n.func
        if isinstance(f, ast.Name) and f.id == name:
            out.append(n)
        elif isinstance(f, ast.Attribute) and f.attr == name:
            out.append(n)
    return out


def _kw(call: ast.Call, name: str) -> ast.keyword | None:
    """返回名为 ``name`` 的关键字实参节点；没有则 None。"""
    for k in call.keywords:
        if k.arg == name:
            return k
    return None


def _funcdef(tree: ast.Module, name: str) -> ast.FunctionDef | None:
    for n in ast.walk(tree):
        if isinstance(n, ast.FunctionDef) and n.name == name:
            return n
    return None


def _mentions_name(node: ast.AST, ident: str) -> bool:
    return any(isinstance(n, ast.Name) and n.id == ident for n in ast.walk(node))


# ══════════════════════ 1. AST：调用点必须传 as_of ══════════════════════

def test_tab16_industry_call_passes_as_of_keyword():
    """批量回测 UI 调用 run_industry_backtest 时必须显式传 as_of=。"""
    calls = _calls_named(_parse(TAB16), "run_industry_backtest")
    assert calls, "tab16_advanced.py 未找到 run_industry_backtest 调用点（结构意外变化）"

    kw = _kw(calls[0], "as_of")
    assert kw is not None, (
        "批量回测调用 run_industry_backtest 未传 as_of= 关键字实参："
        "行业成分退化为「当前成分」，历史区间回测将出现前视（成分漂移）。"
    )
    # 防「假修复」：不得写成 as_of=None 把修复静默中和
    assert not (isinstance(kw.value, ast.Constant) and kw.value.value is None), (
        "as_of= 被写成恒 None：等于没修，行业回测仍取当前成分。"
    )
    # UI 语义：as_of 必须源自起始日 start（而非 end 或常量日期）
    assert _mentions_name(kw.value, "start"), (
        "as_of 实参未引用 start：PIT 基准日应取「回测起始日」。"
    )


# ══════════════════════ 2. AST：as_of 必须透传下去 ══════════════════════

def test_batch_backtest_forwards_as_of_to_industry_db():
    """run_industry_backtest 必须把 as_of 透传给 get_industry_stocks_from_db。"""
    fn = _funcdef(_parse(BATCH), "run_industry_backtest")
    assert fn is not None, "data/batch_backtest.py 未找到 run_industry_backtest"

    calls = _calls_named(fn, "get_industry_stocks_from_db")
    assert calls, "run_industry_backtest 未调用 get_industry_stocks_from_db"

    forwarded = False
    for call in calls:
        kw = _kw(call, "as_of")
        if kw is not None and _mentions_name(kw.value, "as_of"):
            forwarded = True
    assert forwarded, (
        "as_of 未被透传给 get_industry_stocks_from_db："
        "函数形参加了但没往底层传，取成分仍是「当前成分」。"
    )


# ══════════════════════ 3. 行为：monkeypatch 捕获入参 ══════════════════════

def _install_spy(monkeypatch, captured: dict):
    """把 get_industry_stocks_from_db 替换为记录入参的间谍（不连库）。"""
    import data.batch_backtest as bb
    import data.industry_db as idb

    def spy(industry_name, as_of=None):
        captured["industry_name"] = industry_name
        captured["as_of"] = as_of
        return []  # 空成分 → run_industry_backtest 直接返回空 df

    monkeypatch.setattr(bb, "get_industry_stocks_from_db", spy)
    monkeypatch.setattr(idb, "get_industry_stocks_from_db", spy)
    # 防御：即使实现改为先取成分再走 run_sector_backtest，也不得触达真实 K 线
    monkeypatch.setattr(bb, "run_sector_backtest", lambda *a, **k: pd.DataFrame())


def test_behavior_forwards_as_of_value(monkeypatch):
    """传入 as_of='2021-01-01' → 底层必须收到同一值（PIT 基准日接通）。"""
    import data.batch_backtest as bb

    captured: dict = {}
    _install_spy(monkeypatch, captured)

    out = bb.run_industry_backtest(
        object, "银行", "2021-01-01", "2023-01-01", {}, max_stocks=5,
        as_of="2021-01-01",
    )

    assert captured.get("as_of") == "2021-01-01", (
        f"as_of 未到达数据层：收到 {captured.get('as_of')!r}，期望 '2021-01-01'"
    )
    assert captured.get("industry_name") == "银行"
    assert out.empty


def test_behavior_as_of_none_is_backward_compatible(monkeypatch):
    """as_of=None 与「不传 as_of」都必须跑通且透传 None（向后兼容旧调用）。"""
    import data.batch_backtest as bb

    cap_none: dict = {}
    _install_spy(monkeypatch, cap_none)
    bb.run_industry_backtest(object, "银行", "2021-01-01", "2023-01-01", {}, as_of=None)
    assert cap_none.get("as_of") is None

    cap_default: dict = {}
    _install_spy(monkeypatch, cap_default)
    bb.run_industry_backtest(object, "银行", "2021-01-01", "2023-01-01", {})
    assert cap_default.get("as_of") is None


# ══════════════════════ 4. 证伪力（自带） ══════════════════════

def test_call_detector_has_falsification_power(tmp_path):
    """AST(1) 检测器：无 as_of= → 判定「未传」；补上 as_of= → 判定「已传」。"""
    bad = tmp_path / "bad_tab16.py"
    bad.write_text(
        "run_industry_backtest(cls, ind, s, e, p, max_stocks=n)\n",
        encoding="utf-8",
    )
    bad_calls = _calls_named(_parse(bad), "run_industry_backtest")
    assert bad_calls, "检测器漏识别调用点"
    assert _kw(bad_calls[0], "as_of") is None, "检测器把无 as_of 的调用误判为合规"

    good = tmp_path / "good_tab16.py"
    good.write_text(
        "run_industry_backtest(cls, ind, s, e, p, max_stocks=n, as_of=s)\n",
        encoding="utf-8",
    )
    good_calls = _calls_named(_parse(good), "run_industry_backtest")
    kw = _kw(good_calls[0], "as_of")
    assert kw is not None and _mentions_name(kw.value, "s")


def test_forward_detector_has_falsification_power(tmp_path):
    """AST(2) 检测器：不透传 → 检出失败；透传 → 检出成功。"""
    bad = tmp_path / "bad_batch.py"
    bad.write_text(
        "def run_industry_backtest(strategy_cls, industry_name, start, end, params,"
        " max_stocks=30, as_of=None):\n"
        "    symbols = get_industry_stocks_from_db(industry_name)\n"
        "    return symbols\n",
        encoding="utf-8",
    )
    fn = _funcdef(_parse(bad), "run_industry_backtest")
    calls = _calls_named(fn, "get_industry_stocks_from_db")
    assert calls and all(_kw(c, "as_of") is None for c in calls), "不透传样例被误判为合规"

    good = tmp_path / "good_batch.py"
    good.write_text(
        "def run_industry_backtest(strategy_cls, industry_name, start, end, params,"
        " max_stocks=30, as_of=None):\n"
        "    symbols = get_industry_stocks_from_db(industry_name, as_of=as_of)\n"
        "    return symbols\n",
        encoding="utf-8",
    )
    fn = _funcdef(_parse(good), "run_industry_backtest")
    calls = _calls_named(fn, "get_industry_stocks_from_db")
    assert any(
        (kw := _kw(c, "as_of")) is not None and _mentions_name(kw.value, "as_of")
        for c in calls
    ), "透传样例未被检出"
