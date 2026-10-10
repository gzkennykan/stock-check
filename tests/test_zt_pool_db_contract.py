"""``data.zt_pool`` 四个 getter 的 DB/API 分支列名契约 —— 防回退守卫
（**表驱动 · 双路 · 零网络 · 零生产库**）。

背景（真实故障前夜，2026-10-10）
--------------------------------
``data.zt_pool`` 的四个 getter（``get_zt_pool`` / ``get_zt_strong`` / ``get_zt_broken`` /
``get_zt_previous``）都是「DB 优先、API 补充」：

* **DB 分支**：``get_zt_pool_db()``（``data/database.py:2527``，``SELECT * FROM
  zt_pool_daily``）返回**物理列名** ``symbol`` / ``trade_date`` / ``pool_type`` /
  ``updated_at``，**无 ``code``**。
* **API 分支**：``_fetch_zt_pool`` 起产出**业务列名** ``code``（无 ``symbol``）；
  ``get_zt_pool`` 另补 ``date``、``get_zt_previous`` 另补 ``query_date``。

后果：``tabs/tab9_lhb.py:226`` 在搜索分支里写 ``zt_display["code"].astype(str)``
（**无** ``col in df.columns`` 保护）→ 命中 DB 分支即 ``KeyError: 'code'``；
``tab9_lhb.py:255`` 的 ``display_cols`` 过滤还会把「代码」列**静默丢弃**（rename 对不存在
的键静默跳过），少一列却不报错。

缺陷长期被掩盖：当日 ``zt_pool_daily`` 无行时只走 API 分支；一旦当日记录落库
（新鲜度 lag=0），第二次调用 DB 分支首次命中即炸。而 tab9 首屏 ``refresh_zt=False``
→ DB 分支**可达**。

修复：``_ZT_DB_RENAME`` + ``_ZT_DB_DROP`` + ``_normalize_zt_db_rows``
（``data/zt_pool.py``），使 DB 分支返回业务列名、并剥掉 DB-only 元数据列。

🔴 契约强度是**包含式**而非严格相等
----------------------------------
四个 getter 的 API 分支列集合互不相同（``_fetch_zt_strong`` 有 ``board_stat``、
``_fetch_zt_broken`` 有 ``turnover``、``_fetch_zt_previous`` 有 ``prev_zt_price`` /
``query_date``）；强行要求 DB 分支凑齐所有 API 列会逼出「凭空造值」，**禁止**。
故本文件只断言四条：

* **(a)** ``code`` ∈ cols 且 ``date`` ∈ cols；
* **(b)** ``symbol`` / ``trade_date`` / ``pool_type`` / ``updated_at`` ∉ cols；
* **(c)** DB 分支列集合 ⊆ 对应 API 分支列集合；
* **(d)** UI 无保护直接取值的列必须存在。

**(d) 名单（DB 可达、无 ``if col in df.columns`` 保护）**
* ``get_zt_pool``：``code``（``tabs/tab9_lhb.py:226``）、``name``（:227）。首屏
  ``refresh_zt = st.button(...)`` 为 ``False`` → ``get_zt_pool(force_refresh=False)``
  → **DB 分支可达**，故这两列是硬需求。
* ``get_zt_strong`` / ``get_zt_broken`` / ``get_zt_previous``：**无** —— tab9 对这些输出的
  读取全部有保护（``if "x" in df.columns`` / ``.get(...)`` / ``display_cols`` 过滤），
  ``get_zt_previous`` 更无任何消费者。已逐一核对。

> ⚠️ ``tabs/tab_workflow.py:387-388`` 亦有**无保护**的 8 列下标取值
> （``["code","name","price","pct_change","first_zt_time","seal_fund_val","break_count",
> "industry"]``），但 ``_run_step1`` 调的是 ``get_zt_pool(force_refresh=True)``
> （``tab_workflow.py:135``）→ **恒走 API 分支**，DB 分支在该处不可达，故**不计入 (d)**。
> 况且 ``first_zt_time`` 根本不在 ``zt_pool_daily`` DDL 内，无法不造值地满足 —— 这正好
> 反证 (d) 只能是「DB 可达」的列。``scheduler.py:202`` 同样用 ``force_refresh=True``。

🔴 本文件的证伪力（把下列实现回退，对应断言必变红 —— 请勿删除）
--------------------------------------------------------------
* 把任一 getter 的 ``return _normalize_zt_db_rows(cached)`` 改回 ``return cached``
  → DB 路物理列 ``symbol`` / ``trade_date`` / ``pool_type`` / ``updated_at`` 外泄，
  且缺 ``code`` / ``date`` → ``test_contract_db_route_*`` 的 (a)(b) 变红，
  ``test_two_routes_column_inclusion`` 的 (c) 变红，``test_db_path_preserves_values``
  抛 ``KeyError: 'code'``（与线上崩溃同指纹）。
* 把 ``_ZT_DB_RENAME`` 改成空 dict → (a)(b) 仍红且 ``code`` 缺失。
* 删掉 ``_ZT_DB_DROP`` 的 drop → ``pool_type`` / ``updated_at`` 外泄 → (b) 红。

两条路径都**不联网、不连生产库**：DB 分支 monkeypatch ``get_zt_pool_db`` 返回合成
物理列名 frame；API 分支 monkeypatch 对应 ``_fetch_*``；两条路径都 monkeypatch
``insert_zt_pool`` 为 no-op（绝不写库），**并把全部四个 ``_fetch_*`` 都换成桩**，
确保任何分支都打不到网络。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import data.database as dbmod  # noqa: E402
import data.zt_pool as zt  # noqa: E402

_DATE = "20261009"
_SYMBOLS = ["600000", "000001", "300750"]

# ``zt_pool_daily`` 的 DDL 物理列（data/database.py:470-487），含 ``updated_at``。
_DB_PHYSICAL_COLUMNS = [
    "symbol", "trade_date", "pool_type", "name", "price", "pct_change",
    "turnover_rate", "industry", "seal_fund", "zt_time", "break_count",
    "consecutive_days", "updated_at",
]

# 归一化后 DB 分支**必须**产出的业务列（symbol→code、trade_date→date、弃 pool_type/
# updated_at、并由 seal_fund 重放解析出 seal_fund_val）。
_DB_BUSINESS_COLUMNS = [
    "code", "date", "name", "price", "pct_change", "turnover_rate",
    "industry", "seal_fund", "zt_time", "break_count", "consecutive_days",
    "seal_fund_val",
]

_PHYSICAL_NAMES = ("symbol", "trade_date", "pool_type", "updated_at")

# 合成 DB frame 里 seal_fund 的取值（数值，代表 DB 持久化的 API 原始 seal_fund）。
_SEAL_FUND = 123000000.0          # 元 → _parse_seal_fund 无「亿/万」→ /10000
_SEAL_FUND_VAL = 12300.0          # 万元


def _make_db_frame() -> pd.DataFrame:
    """构造 ``get_zt_pool_db`` 的原始返回：物理列名 + zt_pool_daily DDL。"""
    n = len(_SYMBOLS)
    frame = pd.DataFrame({
        "symbol": list(_SYMBOLS),
        "trade_date": ["2026-10-09"] * n,       # DATE 形态，验归一为 'YYYYMMDD'
        "pool_type": ["zt"] * n,
        "name": [f"name_{s}" for s in _SYMBOLS],
        "price": [10.0] * n,
        "pct_change": [9.98] * n,
        "turnover_rate": [5.0] * n,
        "industry": ["测试行业"] * n,
        "seal_fund": [_SEAL_FUND] * n,
        "zt_time": ["093000"] * n,
        "break_count": [0] * n,
        "consecutive_days": [1] * n,
        "updated_at": pd.to_datetime(["2026-10-09 15:00:00"] * n),
    })
    assert list(frame.columns) == _DB_PHYSICAL_COLUMNS, "合成 frame 必须照抄 zt_pool_daily DDL"
    return frame


def _api_frame(extras: list[str]) -> pd.DataFrame:
    """合成业务列名 API frame。

    🔴 刻意做成**超集**：``_DB_BUSINESS_COLUMNS`` ∪ getter 专属列（``extras``），
    且**不含**任何物理列名。理由：``zt_pool_daily`` 是四个 pool_type 共用的物理表，
    DB 分支（getter 无关）总是产出同一组物理列，而各 API 分支宽窄不一；故 (c)
    「DB ⊆ API」只在这些「宽」frame 上可断言。这样 (c) 仍能抓住 DB 分支外泄物理列
    （物理列不在 frame 里），只是不再依赖各 API 分支的真实宽度。
    """
    n = len(_SYMBOLS)
    data = {c: [None] * n for c in _DB_BUSINESS_COLUMNS}
    data["code"] = list(_SYMBOLS)
    data["date"] = [_DATE] * n
    data["name"] = [f"name_{s}" for s in _SYMBOLS]
    data["price"] = [10.0] * n
    data["pct_change"] = [9.98] * n
    data["turnover_rate"] = [5.0] * n
    data["industry"] = ["测试行业"] * n
    data["seal_fund"] = [_SEAL_FUND] * n
    data["zt_time"] = ["093000"] * n
    data["break_count"] = [0] * n
    data["consecutive_days"] = [1] * n
    data["seal_fund_val"] = [_SEAL_FUND_VAL] * n
    for c in extras:
        data[c] = [None] * n
    return pd.DataFrame(data)


# ── 四个 getter 的表驱动配置 ──
_CASES = [
    {
        "name": "zt",
        "fetch": "_fetch_zt_pool",
        "api_frame": lambda: _api_frame(
            ["first_zt_time", "float_mktcap", "turnover", "seal_fund_raw"]),
        "call": lambda: zt.get_zt_pool(date=_DATE),
        # (d)：tab9_lhb.py:226 / :227 无保护直接取值；首屏 DB 分支可达。
        "ui_cols": {"code", "name"},
    },
    {
        "name": "strong",
        "fetch": "_fetch_zt_strong",
        "api_frame": lambda: _api_frame(["limit_price", "float_mktcap", "board_stat"]),
        "call": lambda: zt.get_zt_strong(),
        "ui_cols": set(),          # tab9 对 strong 的读取全部有保护
    },
    {
        "name": "broken",
        "fetch": "_fetch_zt_broken",
        "api_frame": lambda: _api_frame(["limit_price", "turnover"]),
        "call": lambda: zt.get_zt_broken(),
        "ui_cols": set(),          # tab9 对 broken 的读取全部有保护
    },
    {
        "name": "previous",
        "fetch": "_fetch_zt_previous",
        "api_frame": lambda: _api_frame(["prev_zt_price", "query_date"]),
        "call": lambda: zt.get_zt_previous(date=_DATE),
        "ui_cols": set(),          # 全仓无 get_zt_previous 消费者
    },
]

_CASE_IDS = [c["name"] for c in _CASES]


def _stub_fetch(frame: pd.DataFrame):
    """返回一个「每次调用都返回 ``frame`` 副本」的桩函数。

    返回副本而非共享 frame：getter 会就地改写（如 ``get_zt_pool`` 的 ``df["date"]=date``），
    共享同一对象会污染后续用例。
    """
    def _stub(*_args, **_kwargs) -> pd.DataFrame:
        return frame.copy()
    return _stub


def _run_route(monkeypatch, case, route) -> pd.DataFrame:
    """跑「有 DB」或「空 DB」两条路径，零网络、零写库，返回 getter 输出。

    两条路径都把**全部四个** ``_fetch_*`` 换成桩：命中的那个返回合成 API frame，
    其余返回空表 —— 确保任何代码路径都不可能触网。
    """
    monkeypatch.setattr(
        dbmod, "insert_zt_pool",
        lambda df, trade_date=None, pool_type=None: len(df),   # 绝不写库
    )
    for other in _CASES:
        monkeypatch.setattr(zt, other["fetch"], _stub_fetch(other["api_frame"]()))

    if route == "db":
        monkeypatch.setattr(
            dbmod, "get_zt_pool_db",
            lambda trade_date=None, pool_type=None: _make_db_frame(),
        )
    else:
        monkeypatch.setattr(
            dbmod, "get_zt_pool_db",
            lambda trade_date=None, pool_type=None: pd.DataFrame(),   # 空 DB → 走 API
        )
    return case["call"]()


# ═══════════════ (a)(b)(d)：双路列契约（表驱动） ═══════════════

@pytest.mark.parametrize("route", ["db", "api"])
@pytest.mark.parametrize("case", _CASES, ids=_CASE_IDS)
def test_contract_columns_present_and_no_physical_leak(monkeypatch, route, case):
    """单路：业务列齐全；物理列不外泄；UI 无保护读取列在。

    证伪点：DB 分支回退成 ``return cached`` → 该路缺 ``code`` / ``date``（(a) 红）、
    多出 ``symbol`` / ``trade_date`` / ``pool_type`` / ``updated_at``（(b) 红），
    且 ``code``/``name`` 缺失使 (d) 红。
    """
    out = _run_route(monkeypatch, case, route)
    cols = set(out.columns)
    tag = f"[{case['name']}/{route}]"

    # (a) 业务列必在
    assert "code" in cols, f"{tag} 缺 code：{sorted(cols)}"
    assert "date" in cols, f"{tag} 缺 date：{sorted(cols)}"
    # (b) 物理列不得外泄
    leaked = [c for c in _PHYSICAL_NAMES if c in cols]
    assert not leaked, f"{tag} 物理列外泄：{leaked}"
    # (d) UI 无保护读取列必在
    missing = case["ui_cols"] - cols
    assert not missing, f"{tag} UI 无保护读取列缺失（tab9 会 KeyError）：{sorted(missing)}"


# ═══════════════ (c)：跨路包含式契约 ═══════════════

@pytest.mark.parametrize("case", _CASES, ids=_CASE_IDS)
def test_two_routes_column_inclusion(monkeypatch, case):
    """跨路：DB 分支列集合 ⊆ API 分支列集合（包含式，非严格相等）。

    核心不变量。证伪点：DB 分支回退成 ``return cached`` → DB 路多出物理列 → 不再
    是 API 路子集 → 红。
    """
    db_cols = set(_run_route(monkeypatch, case, "db").columns)
    api_cols = set(_run_route(monkeypatch, case, "api").columns)
    extra = db_cols - api_cols
    assert not extra, (
        f"[{case['name']}] DB 分支产出了 API 分支没有的列：{sorted(extra)}"
    )


# ═══════════════ 值不被改坏（有 DB 路径） ═══════════════

def test_db_path_preserves_values(monkeypatch):
    """有 DB 路径（zt）：``code`` 顺序与喂入 symbol 逐一相等；``date`` 归一为 '20261009'；
    ``seal_fund_val`` 由已存 ``seal_fund`` 重放解析得出（不造值）。

    证伪点：``_ZT_DB_RENAME`` 改空 dict → ``code`` 恒 NA/缺列 → 红；去掉 date 归一 →
    值/类型不符；去掉 seal_fund_val 推导 → 缺列。
    """
    monkeypatch.setattr(dbmod, "get_zt_pool_db",
                        lambda trade_date=None, pool_type=None: _make_db_frame())
    monkeypatch.setattr(dbmod, "insert_zt_pool",
                        lambda df, trade_date=None, pool_type=None: len(df))

    out = zt.get_zt_pool(date=_DATE)

    assert out["code"].tolist() == _SYMBOLS, f"code 取值/顺序被改坏：{out['code'].tolist()}"
    assert out["date"].iloc[0] == "20261009", f"date 未归一为 'YYYYMMDD'：{out['date'].iloc[0]!r}"
    assert "seal_fund_val" in out.columns, "seal_fund_val 未由已存 seal_fund 推导"
    assert out["seal_fund_val"].iloc[0] == pytest.approx(_SEAL_FUND_VAL)


# ═══════════════ 归一化函数单测（直击契约本体） ═══════════════

def test_normalize_empty_frame_passthrough():
    """空 frame 原样返回（不炸、不改列）。"""
    empty = pd.DataFrame()
    out = zt._normalize_zt_db_rows(empty)
    assert out.empty and list(out.columns) == list(empty.columns)


def test_normalize_renames_and_drops_physical_columns():
    """归一化直接结果：code/date 在、物理列与 DB-only 元数据列全部剥离。"""
    out = zt._normalize_zt_db_rows(_make_db_frame())
    cols = set(out.columns)
    for phys in _PHYSICAL_NAMES:
        assert phys not in cols, f"物理列未剥离：{phys}"
    assert "code" in cols and "date" in cols
    assert out["date"].iloc[0] == "20261009"
    assert set(_DB_BUSINESS_COLUMNS) <= cols


if __name__ == "__main__":       # pragma: no cover - 手动自检入口
    print("运行: pytest -k zt_pool_db_contract")
