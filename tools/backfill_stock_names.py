"""回填 ``stock_info.name`` —— 从 screener 本地缓存补齐缺失的股票名称。

为什么要这个工具（2026-12-12）
------------------------------------------------
``upsert_stock_info()``（``data/database.py:926``）**全仓库零调用点**，唯一会写
``stock_info`` 的是 ``data/industry_db.py:45``，而它只写 ``symbol, industry``：

    INSERT OR REPLACE INTO stock_info (symbol, industry, updated_at) VALUES (?, ?, ...)

⇒ ``stock_info.name`` **没有任何写入链路**，现有名字全是历史遗留，新股会一只只掉队。
实测 688825（长鑫科技，科创板新股）在诊断表里名称列空白。

``_stock_name_map_db()`` 已改为运行时从 screener 缓存补缺（见 2026-12-12 修复），
但那只是**兜底**：每次渲染都要读 CSV，且缓存过期/不存在时仍会缺名。
本工具把名字**真正写回表里**，让表自我修复，不再依赖运行时补缺。

🔴 三条口径（都不许改）
------------------------------------------------
1. **只补缺，绝不覆盖**。``stock_info`` 已有有效名（``name`` 非 NULL 且非空串）
   的行**一律不动** —— 它是历史沉淀，screener 是实时快照，两者对 ST/更名个股
   可能不一致，覆盖会引入回归。
2. **不得破坏 ``industry`` 列**。``industry_db`` 只写 symbol/industry，本工具只写
   symbol/name，两条链路必须正交。已实测（2026-12-12，DuckDB 1.5.4）：
   ``UPDATE ... SET name=`` 与 ``INSERT OR REPLACE (symbol, name, updated_at)``
   **均保留未列出的列**，industry 不受影响。
3. **不联网**。只读本地 ``data_cache/_screener_cache.csv``（与运行时补缺同源）。
   缓存不存在就报错退出，不去调 ``get_stock_list()``（它会抓全市场行情）。

用法::

    python tools/backfill_stock_names.py --dry-run     # 只看不写（默认）
    python tools/backfill_stock_names.py --apply       # 真写库
    python tools/backfill_stock_names.py --apply --db <path>   # 指定库（测试用）

退出码：``0`` 成功（含 dry-run）/ ``2`` 环境错误（缓存缺失、库打不开）。
"""
from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

import duckdb

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from data.database import DB_PATH

#: screener 实时行情缓存（与 ``data.screener._CACHE_FILE`` 同一个文件）。
#: 这里**硬编码路径而不 import**，避免 import 副作用；测试用 ``--cache`` 覆盖。
DEFAULT_CACHE = _ROOT / "data_cache" / "_screener_cache.csv"


def read_cache(cache_path: Path) -> dict[str, str]:
    """读 screener 缓存，返回 ``{6位代码: 名称}``；空名与空代码一律跳过。

    🔴 代码必须 ``zfill(6)``：screener 源容易丢前导零（``000001`` → ``1``）。

    🔴 **空代码必须在补零之前就丢弃**：``"".zfill(6)`` 会变成 ``"000000"``，
    看起来像个合法代码，实则会把一条假记录写进 ``stock_info``
    （2026-12-12 守卫测试抓到）。
    """
    out: dict[str, str] = {}
    with open(cache_path, "r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            raw_code = (row.get("code") or "").strip()
            name = (row.get("name") or "").strip()
            if not raw_code or not name:
                continue                      # 空代码/空名都丢弃（先于 zfill）
            code = raw_code.zfill(6)
            if not code.isdigit():
                continue                      # 非数字代码不是 A 股，丢弃
            out[code] = name
    return out


def plan_backfill(cache: dict[str, str], existing: dict[str, str | None]) -> tuple[dict, dict]:
    """纯函数：算出「要新增的行」与「要补名的行」。

    :param cache: ``{code: name}``，来自 screener 缓存
    :param existing: ``{code: name_or_None}``，``stock_info`` 现有全部行
        （**必须传全量行而非只传有名字的**：要靠它区分「整行不存在」与「有行但名为空」）
    :return: ``(to_insert, to_update)``

    🔴 判据只有一条：**``stock_info`` 里没有有效名 ⇒ 用缓存补**。
    「整行不存在」与「有行但 name 为 NULL/空串」对下游等价（都表现为查不到名），
    但写入方式不同（前者 INSERT，后者 UPDATE），故分开返回。
    """
    to_insert: dict[str, str] = {}
    to_update: dict[str, str] = {}
    for code, name in cache.items():
        if code not in existing:
            to_insert[code] = name                 # 情况 1：整行不存在（新股）
        else:
            cur = existing[code]
            if cur is None or not str(cur).strip():
                to_update[code] = name              # 情况 2：有行但名为空
            # else: 已有有效名 → 绝不覆盖（口径 1）
    return to_insert, to_update


def apply_backfill(con, to_insert: dict, to_update: dict) -> tuple[int, int]:
    """把计划写进库。**只碰 name 与 updated_at**，不动 industry / market / listed_date。

    🔴 写入语义（2026-12-12 实测，DuckDB 1.5.4）：
    ``INSERT OR REPLACE`` **保留未列出的列**，即给已有行只补 ``(symbol, name)``
    并不会冲掉它的 industry。**但本工具仍对 UPDATE 分支用 UPDATE 语句**，
    因为「依赖 REPLACE 保留列」是隐式契约，一旦 DuckDB 版本行为变化就会静默丢数据；
    UPDATE 的语义是显式的，不依赖该契约。
    """
    n_ins = 0
    for code, name in to_insert.items():
        con.execute(
            "INSERT OR REPLACE INTO stock_info (symbol, name, updated_at) "
            "VALUES (?, ?, CURRENT_TIMESTAMP)", [code, name])
        n_ins += 1
    n_upd = 0
    for code, name in to_update.items():
        con.execute(
            "UPDATE stock_info SET name = ?, updated_at = CURRENT_TIMESTAMP "
            "WHERE symbol = ?", [name, code])
        n_upd += 1
    return n_ins, n_upd


def load_existing(con) -> dict[str, str | None]:
    """读出 ``stock_info`` **全量**行的 ``{symbol: name}``（name 可为 None）。"""
    rows = con.execute("SELECT symbol, name FROM stock_info").fetchall()
    return {str(s).strip().zfill(6): n for s, n in rows if s}


def _ensure_table(con) -> None:
    con.execute("""
        CREATE TABLE IF NOT EXISTS stock_info (
            symbol      VARCHAR(10)   PRIMARY KEY,
            name        VARCHAR(50),
            market      VARCHAR(10),
            industry    VARCHAR(100),
            listed_date DATE,
            updated_at  TIMESTAMP     DEFAULT CURRENT_TIMESTAMP
        )
    """)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="从 screener 缓存回填 stock_info.name")
    ap.add_argument("--apply", action="store_true",
                    help="真写库；**默认只 dry-run**（口径类写库必须显式确认）")
    # 🔴 显式接受 --dry-run：它是**默认行为**，但文档与用户习惯都会写这个 flag。
    #    2026-12-12 实跑时因「未定义该参数」直接 rc=2，文档写的用法跑不通 ——
    #    接受它只是消除歧义（store_true 后恒为 False，不影响 --apply 语义）。
    ap.add_argument("--dry-run", action="store_true",
                    help="只看不写（**默认行为**，写出来只为让文档里的用法能跑通）")
    ap.add_argument("--cache", default=str(DEFAULT_CACHE), help="screener 缓存 CSV 路径")
    ap.add_argument("--db", default="", help="目标库路径（默认生产库；测试用）")
    ap.add_argument("--limit", type=int, default=0,
                    help="最多处理多少只（0 = 不限），用于小范围试跑")
    a = ap.parse_args(argv)

    cache_path = Path(a.cache)
    if not cache_path.exists():
        print(f"[abort] screener 缓存不存在: {cache_path}")
        print("[abort] 先在应用里跑一次选股/行情刷新生成缓存，本工具不联网。")
        return 2

    try:
        cache = read_cache(cache_path)
    except Exception as exc:  # noqa: BLE001
        print(f"[abort] 读取缓存失败: {type(exc).__name__}: {exc}")
        return 2
    if not cache:
        print(f"[abort] 缓存为空（无 code/name 列）: {cache_path}")
        return 2

    db = a.db or str(DB_PATH)
    try:
        con = duckdb.connect(db, read_only=False)
    except Exception as exc:  # noqa: BLE001
        print(f"[abort] 打不开库 {db}: {type(exc).__name__}: {exc}")
        print("[abort] 若提示被占用，请先关掉 Streamlit 应用。")
        return 2

    try:
        _ensure_table(con)
        existing = load_existing(con)
        to_insert, to_update = plan_backfill(cache, existing)

        if a.limit:
            to_insert = dict(list(to_insert.items())[:a.limit])
            to_update = dict(list(to_update.items())[:a.limit])

        n_ins, n_upd = len(to_insert), len(to_update)
        n_have = len(cache) - n_ins - n_upd
        print(f"[scan] 缓存 {len(cache)} 只 / stock_info 现有 {len(existing)} 行")
        print(f"[plan] 新增行 {n_ins} · 补名 {n_upd} · 已有有效名跳过 {n_have}")

        for code in list(to_insert)[:10]:
            print(f"   + {code} {to_insert[code]}")
        for code in list(to_update)[:10]:
            print(f"   ~ {code} {to_update[code]}")
        if n_ins + n_upd > 20:
            print(f"   ...（其余 {n_ins + n_upd - 20} 只略）")

        if not a.apply:
            print("[dry-run] 未写库。确认无误后加 --apply 真跑。")
            return 0

        ins, upd = apply_backfill(con, to_insert, to_update)
        print(f"[done] 已写入：新增 {ins} 行 · 补名 {upd} 行")
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit(main())
