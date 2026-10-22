"""DuckDB「等值查静默丢行 + 主键索引不一致」常驻哨兵 CLI。

背景
----
DuckDB 的 filter_pushdown 优化器 + 过期行组 zone-map 统计，会让
`WHERE symbol = ?` 这类等值查整块跳过、**静默返回空集**（曾致全库
5,241/5,252 只股票读不到数据，且返回的"看起来很正常"）。
本脚本周期性跑一次对照体检：等值查 vs 范围查（>= v AND <= v），两者必须相等。

除了一致性，本哨兵还盯三件事：

1. **死块比例**（`free_pct`）：删除/覆盖后 DuckDB 文件里会留下空闲块，
   free_pct 偏高说明需要跑压缩回收；free_pct 超阈时退出码转为 **3**，
   从而能被调度 / CI 当作告警信号（不再只是 print）。
2. **主键索引与数据一致性**（`--pk-probe`）：`daily_kline` 的主键
   ART 索引 / zone-map 若与真实数据行不一致，等值查 `symbol = ?` 会少于
   全扫 `trim(symbol) = ?`。2026-09-26 / 09-27 / 09-30 三次每日同步的
   `refresh_qfq` 第 (3) 步 `INSERT OR REPLACE ... Duplicate key` 崩溃，
   根因即此。该探针**纯只读**，能在**下一次同步之前**把坏库揪出来。
3. **全库所有索引 / 主键与数据一致性**（`--index-probe`，M13-A 新增）：把
   「等值查 vs 全扫」的对照从 `daily_kline.symbol` **推广到全库每一个带
   索引的表列**——既枚举 `duckdb_indexes()` 的次要索引，也枚举
   `duckdb_constraints()` 里 `PRIMARY KEY` 的主键 ART（实测主键**不**出现在
   `duckdb_indexes()`），逐个 key 对照。损坏是**按 key 局部**的（同一索引
   某个日期值丢行、另一个正常），故必须逐 key 采样而非只看一个。真值基准用
   `GROUP BY col` 全表计数（无过滤谓词，免疫 pushdown）。任一索引不一致 →
   退出码 **4**。
4. **写侧索引探针**（`--write-probe`，可选、**默认关闭**）：上面 1~3 走的都是
   **读**路径。实测存在一类**读侧完全看不见**的 ART 索引损坏：2026-10-16
   `lhb_daily.trade_date = '2026-09-30'` 在裸连接下读侧正常，但在**库副本**
   上跑幂等 `UPDATE lhb_daily SET trade_date = trade_date WHERE
   trade_date = '2026-09-30'` 时 **`COMMIT`** 抛
   `Failed to delete all rows from index. Only deleted 0 out of 66 rows`
   （小表等值查走 SEQ_SCAN，故读侧必然看不见）。
   该探针复制整库到副本、逐 key 跑幂等 UPDATE、每用例隔离在独立子进程
   （COMMIT-FATAL 会使 DuckDB 实例失效，文件本身无损），**绝不写生产库**；
   确认损坏 → 退出码 **5**。因需复制整个库文件，默认关闭。

用法
----
    python tools/check_db_integrity.py                    # 抽样 200，人读摘要
    python tools/check_db_integrity.py --sample 500       # 加大抽样
    python tools/check_db_integrity.py --json             # 机器可读（接调度/CI）
    python tools/check_db_integrity.py --db path.duckdb   # 体检指定库文件
    python tools/check_db_integrity.py --max-free-pct 20  # 自定义死块告警阈值
    python tools/check_db_integrity.py --no-bloat-alert   # 关闭死块告警
    python tools/check_db_integrity.py --pk-sample 50     # 主键探针采样条数
    python tools/check_db_integrity.py --no-pk-probe      # 关闭主键索引探针
    python tools/check_db_integrity.py --index-sample 50  # 全库索引探针每列采样条数
    python tools/check_db_integrity.py --no-index-probe   # 关闭全库索引探针
    python tools/check_db_integrity.py --write-probe      # 写侧探针（复制整库，较慢）
    python tools/check_db_integrity.py --write-probe-sample 10 --write-probe-keep-copy

退出码
------
    0  一切正常（等值查一致、所有索引/主键一致、且未开死块告警或 free_pct <= 阈值）
    2  体检本身失败（库打不开 / 抽样抛异常）或等值查 vs 范围查不一致
       —— 优先级最高，压过 5 / 4 / 3
    5  **写侧探针确认索引损坏**（仅 `--write-probe` 时可出现）：副本上幂等
       UPDATE 的 `COMMIT` 抛 `Failed to delete all rows from index`。
       读侧看不见此类损坏，故严重度高于 4
    4  **任一索引与数据不一致** —— 主键探针（`--pk-probe`）或全库索引探针
       （`--index-probe`）报不一致（等值查 `col = ?` 少于全扫真值，或全表计数
       不一致）
    3  等值查一致、所有索引一致，但死块偏多（free_pct 严格大于 --max-free-pct）
       —— 可用 --no-bloat-alert 关闭

    优先级：2 > 5 > 4 > 3 > 0（同时命中多个时返回优先级最高的那个）。
    用 `--no-bloat-alert` 关闭死块告警后，只余 0 / 2 / 4 三态。
    用 `--no-pk-probe --no-index-probe` 关掉两个索引探针后，不会返回 4。
    写侧探针**默认关闭**（`--write-probe` 才开），且它未能运行时**不改变**
    退出码，因此不开 `--write-probe` 时永远不会返回 5。

    ⚠ **退出码 4 的语义边界**：本工具的 `4` = 「库内**索引/数据不一致**」，
    与 `tools/check_data_freshness.py` 的 `4` = 「数据**超期**」是**不同可执行
    文件的不同语义，切勿混淆**。二者各自独立、互不依赖。

⚠ 说明：主键探针检测的是「等值查路径（ART 索引 / zone-map）与真实数据行数
**不一致**」——该损坏库里 **至少同时存在两种表现**：

  * **zone-map 丢行**：默认优化器下 `symbol = ?`（zone-map 整块跳过）少于
    全扫 `trim(symbol) = ?`；一旦 `SET disabled_optimizers='filter_pushdown'`
    就会被**完全掩盖**（实测同一坏库：1250 → 1253）。也正因如此，本探针
    **不能**复用 `get_connection()`（它恰好禁用了 filter_pushdown，会漏报）。
  * **ART 索引项不一致**：即便禁用 filter_pushdown，在该坏库上执行
    `DELETE FROM daily_kline WHERE symbol='000001'` 仍会 FATAL：
    `Failed to delete all rows from index. Only deleted 0 out of 1 rows`
    （DuckDB 自报索引项删不掉）。

因此本探针**不强行区分**是 zone-map 还是 ART 索引，两者都是**必须报警的库
内部不一致**，一律报 4。

说明：本脚本对**生产库只读**，不建表、不写库，也不会触发任何同步/回填路径。
唯一例外是 `--write-probe`：它在**库副本**上执行写语句（幂等 UPDATE），副本
跑完即删；它**绝不**对生产库写入（护栏见 tools/index_write_probe.py）。
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# free_pct 超过此值提示可做压缩（死块偏多）
_FREE_PCT_HINT = 30.0
# 摘要里最多列出多少条不一致明细
_MAX_LIST = 20
# 主键探针：按 key 升序 / 降序各补的极值条数（避免只看热门 key）
_PK_EDGE = 5


# ─────────────────────────── 纯函数层（不碰 IO） ───────────────────────────

def classify_pk_probe(whole_eq: int, whole_full: int,
                      samples: list[dict]) -> dict:
    """纯函数：判定「等值查 vs 全扫」是否一致（不碰 IO，便于单测）。

    入参全是**数字 / 普通 dict**，不依赖 DuckDB，因此「坏索引」造不出来的
    场景也能在单测里直接喂数字验证判别逻辑。

    :param whole_eq: 全表等值查计数（真实取数见 :func:`probe_pk_index_consistency`）。
    :param whole_full: 全表全扫计数。
    :param samples: 逐 key 采样结果，每项形如
        ``{"symbol": "000001", "eq": 1250, "full": 1253}``；``symbol`` 仅作标识。
    :return: dict::

            {
              "ok": bool,                     # 全部一致 → True
              "whole_table": {"eq":.., "full":.., "diff":.., "inconsistent": bool},
              "mismatches": [{"symbol":.., "eq":.., "full":.., "diff":..}, ...],
              "checked": int,                 # 实际判定的样本数
            }

    规则：``whole_eq != whole_full`` → 不一致；任一 ``sample["eq"] !=
    sample["full"]`` → 不一致。``ok = not 不一致``。
    """
    whole_eq = int(whole_eq)
    whole_full = int(whole_full)
    whole_table = {
        "eq": whole_eq,
        "full": whole_full,
        "diff": whole_full - whole_eq,
        "inconsistent": whole_eq != whole_full,
    }

    mismatches: list[dict] = []
    for s in samples:
        eq = int(s["eq"])
        full = int(s["full"])
        if eq == full:
            continue
        mismatches.append({
            "symbol": s.get("symbol"),
            "eq": eq,
            "full": full,
            "diff": full - eq,
        })

    return {
        "ok": (not whole_table["inconsistent"]) and not mismatches,
        "whole_table": whole_table,
        "mismatches": mismatches,
        "checked": len(samples),
    }


def compare_value_counts(samples: list[dict]) -> list[dict]:
    """纯函数：把「逐值等值查 vs 全扫真值」的对照结果筛出不一致项（不碰 IO）。

    入参全是普通 dict / str / int，不依赖 DuckDB，便于单测直接喂数字
    （例如 ``eq`` 比 ``truth`` 少几行 / 多几行）。

    :param samples: 每项形如
        ``{"table": str, "column": str, "value": .., "eq": int, "truth": int}``。
    :return: mismatch 子集，每项
        ``{"table":.., "column":.., "value":.., "eq":.., "truth":..}``。
        规则：``eq != truth`` 即不一致（**少行或多行都算**），``eq == truth`` 跳过。
    """
    mismatches: list[dict] = []
    for s in samples:
        eq = int(s["eq"])
        truth = int(s["truth"])
        if eq == truth:
            continue
        mismatches.append({
            "table": s.get("table"),
            "column": s.get("column"),
            "value": s.get("value"),
            "eq": eq,
            "truth": truth,
        })
    return mismatches


# ─────────────────────────────── IO 层 ───────────────────────────────

def _sample_keys(conn, table: str, key_col: str, sample_size: int) -> list:
    """**确定性**采样 key 列表（禁止随机，保证结果可复现）。

    采样规则（写死，便于复现日报）：
      1. 频次最高的 ``sample_size`` 个 key：``GROUP BY key ORDER BY
         count(*) DESC, key ASC LIMIT sample_size``；
      2. 再补按 key **升序**前 :data:`_PK_EDGE`（5）个与**降序**前
         :data:`_PK_EDGE`（5）个（覆盖极值，避免只看热门 key）；
      3. 三部分**按出现顺序去重**合并。

    :param conn: 只读 DuckDB 连接。
    :param table: 目标表名（调用方保证是可信常量）。
    :param key_col: 主键列名（调用方保证是可信常量）。
    :param sample_size: 频次采样条数。
    :return: key 列表（保持去重后的稳定顺序）。
    """
    picked: list = []
    seen: set = set()

    def _add(rows) -> None:
        for (v,) in rows:
            if v not in seen:
                seen.add(v)
                picked.append(v)

    if sample_size > 0:
        _add(conn.execute(
            f"SELECT {key_col} FROM {table} GROUP BY {key_col} "
            f"ORDER BY count(*) DESC, {key_col} ASC LIMIT ?",
            [int(sample_size)]).fetchall())
    _add(conn.execute(
        f"SELECT {key_col} FROM {table} GROUP BY {key_col} "
        f"ORDER BY {key_col} ASC LIMIT ?", [_PK_EDGE]).fetchall())
    _add(conn.execute(
        f"SELECT {key_col} FROM {table} GROUP BY {key_col} "
        f"ORDER BY {key_col} DESC LIMIT ?", [_PK_EDGE]).fetchall())
    return picked


def probe_pk_index_consistency(conn, table: str = "daily_kline",
                               key_col: str = "symbol",
                               sample_size: int = 20) -> dict:
    """只读探针：检测主键索引 / zone-map 与真实数据是否一致。

    对照「等值查路径」与「全扫路径」：

    * 全表：``SELECT count(*)`` vs ``SELECT count(*) WHERE trim(key) IS NOT NULL``；
    * 逐样本：``SELECT count(*) WHERE key = ?``（可能走 ART 索引 / zone-map）
      vs ``SELECT count(*) WHERE trim(key) = ?``（函数包裹，强制全扫）。

    ⚠ **必须用默认优化器（filter_pushdown 开启）的只读连接**：实测在同一坏库上，
    ``SET disabled_optimizers='filter_pushdown'`` 后 ``key = ?`` 与 ``trim(key) = ?``
    会**重新变成一致**（zone-map 丢行被掩盖）。因此本探针**不能**复用
    ``get_connection()``（它禁用了 filter_pushdown），须另开一条干净的只读连接，
    且要在 ``check_index_integrity`` **之前**运行（后者会缓存一条读连接，
    导致同文件不同 config 无法再开只读连接）。

    该损坏库**至少同时存在两种表现**：上述 **zone-map 丢行**（本探针抓的就是它），
    以及 **ART 索引项不一致**——后者即便禁用 filter_pushdown 也仍会暴露，实测
    ``DELETE FROM daily_kline WHERE symbol='000001'`` 报 FATAL
    ``Failed to delete all rows from index. Only deleted 0 out of 1 rows``。
    本探针不强行区分两者，凡不一致一律报警。

    逐样本 key 采用确定性采样（见 :func:`_sample_keys`），最后交给
    :func:`classify_pk_probe` 判定。

    :param conn: **只读** DuckDB 连接（调用方负责打开与关闭）。
    :param table: 目标表名，默认 ``daily_kline``。
    :param key_col: 主键首列名，默认 ``symbol``。
    :param sample_size: 频次采样条数，默认 20。
    :return: :func:`classify_pk_probe` 的返回，另附
        ``table`` / ``key_col`` / ``sampled`` 三个上下文键。
    """
    sample_size = max(0, int(sample_size))

    whole_eq = int(conn.execute(
        f"SELECT count(*) FROM {table}").fetchone()[0])
    whole_full = int(conn.execute(
        f"SELECT count(*) FROM {table} "
        f"WHERE trim({key_col}) IS NOT NULL").fetchone()[0])

    sampled = _sample_keys(conn, table, key_col, sample_size)

    samples: list[dict] = []
    for key in sampled:
        eq = int(conn.execute(
            f"SELECT count(*) FROM {table} WHERE {key_col} = ?",
            [key]).fetchone()[0])
        full = int(conn.execute(
            f"SELECT count(*) FROM {table} WHERE trim({key_col}) = ?",
            [key]).fetchone()[0])
        samples.append({"symbol": key, "eq": eq, "full": full})

    result = classify_pk_probe(whole_eq, whole_full, samples)
    result["table"] = table
    result["key_col"] = key_col
    result["sampled"] = [str(k) for k in sampled]
    return result


# ──────────────── 全库 ART 索引探针（M13-A：覆盖所有索引/主键） ────────────────

def _quote_ident(name) -> str:
    """把标识符安全地包成双引号形式（内部双引号翻倍），用于 SQL 拼接。"""
    return '"' + str(name).replace('"', '""') + '"'


def _unquote_ident(name) -> str:
    """去掉标识符两侧的引号（``"`` / `` ` `` / ``'``），并把**转义引号**还原。

    SQL 里引号内的同种引号以「翻倍」转义：``"we""ird"`` 代表列名 ``we"ird``。
    旧实现只做 ``s[1:-1]``（不还原转义），遇到这种列名会解析出 ``we""ird``，
    随后 :func:`_column_counts` 抛
    ``Binder Error: column "we""ird" not found`` ⇒ 该索引被**静默跳过**（漏检）。
    """
    s = str(name).strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "`", "'"):
        q = s[0]
        s = s[1:-1].replace(q + q, q)
    return s.strip()


def split_unmatchable_keys(values) -> tuple[list, int]:
    """纯函数：把采样值拆成 ``(可用于等值对照的值, 被剔除的 NaN 个数)``。

    ``NaN`` **不能**用等值谓词匹配（``WHERE col = NaN`` 在 SQL 里恒为空），且
    ``float('nan') in {…}`` 恒为 ``False`` —— 旧实现靠
    ``if v not in baseline: continue`` 把 NaN **静默**丢出采样，使
    ``checked_values`` 莫名少于采样数。这里显式识别 NaN（``math.isnan``）并单独计数，
    由调用方写进 ``skipped``，把**静默**缺口变成**显式**缺口。

    :param values: 采样到的值（可含 ``None`` / ``NaN``）。
    :return: ``(usable, nan_count)``；``None`` 一律丢弃（NULL 不参与等值对照）。
    """
    usable: list = []
    nan_count = 0
    for v in values:
        if v is None:
            continue
        if isinstance(v, float) and math.isnan(v):
            nan_count += 1
            continue
        usable.append(v)
    return usable, nan_count


def _parse_index_columns(sql, expressions) -> list[str]:
    """从 ``CREATE INDEX`` 的 ``sql`` / ``expressions`` 中解析索引列名。

    DuckDB 1.5.4 实测：``duckdb_indexes().expressions`` 是**字符串**
    ``'[b, c]'``，``sql`` 是 ``'CREATE INDEX i ON t(b, c);'``。
    优先用 ``sql``（取最后一对括号内的列清单，最稳），退化用 ``expressions``。
    两处都解析不出则返回 ``[]``。
    """
    text = str(sql) if sql is not None else ""
    if text:
        m = re.search(r"\(([^()]*)\)\s*;?\s*$", text, re.DOTALL)
        if m:
            cols = [_unquote_ident(c) for c in m.group(1).split(",")]
            cols = [c for c in cols if c]
            if cols:
                return cols
    expr = str(expressions).strip() if expressions is not None else ""
    if expr.startswith("[") and expr.endswith("]"):
        expr = expr[1:-1]
    return [c for c in (_unquote_ident(x) for x in expr.split(",")) if c]


def _as_column_list(colnames) -> list[str]:
    """把 ``constraint_column_names``（真 LIST，或退化字符串）规整成列名列表。"""
    if colnames is None:
        return []
    if isinstance(colnames, (list, tuple)):
        return [str(c) for c in colnames]
    s = str(colnames).strip()
    if s.startswith("[") and s.endswith("]"):
        s = s[1:-1]
    return [c for c in (_unquote_ident(x) for x in s.split(",")) if c]


def plan_secondary_rebuild(mismatches, index_rows,
                           primary_names=None) -> tuple[list[dict], list[str]]:
    """纯函数：从「一致性 mismatch」与「索引清单」算出该重建哪些**二级**索引。

    🔴 **主键索引永不自动重建**：主键不一致通常意味着数据本身损坏（重复/丢失行），
    重建索引只会掩盖问题。这里显式把它们挑出来放进 ``skipped_primary``，
    交给人工处置。

    判定「是主键」有三道闸（任一命中即跳过）：
      1. 名字出现在 ``primary_names``（取自 ``duckdb_constraints()``，最可靠）；
      2. SQL 里含 ``PRIMARY``；
      3. 名字以 ``_pkey`` 结尾（DuckDB 自动生成主键索引的命名约定）。

    :param mismatches: :func:`probe_all_indexes` 的 ``mismatches``，
        每项至少含 ``table`` / ``column``。
    :param index_rows: ``[(index_name, table_name, sql), ...]``
        （取自 ``duckdb_indexes()``；该目录表本身不含主键）。
    :param primary_names: 主键约束名集合（可选，建议由调用方从
        ``duckdb_constraints()`` 取）。
    :return: ``(to_rebuild, skipped_primary)``
        * ``to_rebuild``: ``[{"name","table","sql"}]``，按入参顺序去重；
        * ``skipped_primary``: 命中了 mismatch 但被判定为主键的索引名。

    **证伪力**：若有人删掉主键三道闸，
    ``tests/test_index_integrity.py::test_plan_never_rebuilds_primary`` 立刻变红。
    """
    bad = {(m.get("table"), m.get("column")) for m in (mismatches or [])}
    if not bad:
        return [], []

    pk = {str(n) for n in (primary_names or [])}
    to_rebuild: list[dict] = []
    skipped_primary: list[str] = []
    seen: set[str] = set()
    for row in (index_rows or []):
        try:
            name, table, sql = row[0], row[1], row[2]
        except (TypeError, IndexError):
            continue
        if not sql or not name:
            continue
        cols = _parse_index_columns(sql, None)
        if not cols:
            continue                      # 解析不出列名 → 不敢动，留人工
        if not any((table, c) in bad for c in cols):
            continue
        n = str(name)
        is_pk = (n in pk
                 or "PRIMARY" in str(sql).upper()
                 or n.endswith("_pkey"))
        if is_pk:
            skipped_primary.append(n)
            continue
        if n in seen:
            continue
        seen.add(n)
        to_rebuild.append({"name": n, "table": str(table), "sql": str(sql)})
    return to_rebuild, skipped_primary


def rebuild_secondary_indexes(db_path, mismatches) -> dict:
    """按 :func:`plan_secondary_rebuild` 的结果 DROP + CREATE 二级索引并 CHECKPOINT。

    :param db_path: 库文件路径（需要**可写**打开；被应用独占时会抛异常）。
    :param mismatches: 同 :func:`plan_secondary_rebuild`。
    :return: ``{"rebuilt": [name...], "skipped_primary": [...], "errors": [...]}``
    """
    import duckdb

    out = {"rebuilt": [], "skipped_primary": [], "errors": []}
    con = duckdb.connect(str(db_path), read_only=False)
    try:
        rows = con.execute(
            "SELECT index_name, table_name, sql FROM duckdb_indexes()").fetchall()
        try:
            pk_names = [r[0] for r in con.execute(
                "SELECT constraint_name FROM duckdb_constraints() "
                "WHERE constraint_type = 'PRIMARY KEY'").fetchall()]
        except Exception:                 # noqa: BLE001 - 目录表不可用则退化为空
            pk_names = []
        to_rebuild, skipped = plan_secondary_rebuild(mismatches, rows, pk_names)
        out["skipped_primary"] = skipped
        for item in to_rebuild:
            name = item["name"]
            try:
                con.execute(f"DROP INDEX IF EXISTS {_quote_ident(name)}")
                con.execute(item["sql"])
                out["rebuilt"].append(name)
            except Exception as exc:      # noqa: BLE001 - 单条索引失败不影响其余
                out["errors"].append(f"{name}: {exc}")
        if out["rebuilt"]:
            con.execute("CHECKPOINT")
    finally:
        con.close()
    return out


def list_index_targets(conn) -> list[dict]:
    """枚举全库所有 ART 索引目标：次要索引 + 主键，跳过 0 行表。

    * **次要索引**来自 ``duckdb_indexes()``（实测本库 ``is_primary`` 全为
      False；列名优先从 ``sql`` 解析，退化用 ``expressions``）。
    * **主键**来自 ``duckdb_constraints()`` 中 ``constraint_type='PRIMARY KEY'``
      —— 实测 DuckDB 的主键 **不** 出现在 ``duckdb_indexes()``（只枚举后者会
      漏掉全部主键 ART），列名取真正的 LIST 列 ``constraint_column_names``。

    :param conn: 只读 DuckDB 连接。
    :return: 每项 ``{"table","name","columns","kind"}``，
        ``kind`` ∈ {``"secondary"``, ``"primary"``}；按 ``(table, kind, name)``
        **确定性排序**。单表枚举异常只跳过该表，**不抛异常**。
    """
    targets: list[dict] = []

    try:
        index_rows = conn.execute(
            "SELECT index_name, table_name, expressions, sql, is_primary "
            "FROM duckdb_indexes()").fetchall()
    except Exception:  # noqa: BLE001 - 目录表不可用时退化为空，不崩
        index_rows = []
    for index_name, table_name, expressions, sql, is_primary in index_rows:
        if is_primary:
            continue  # 主键统一走 constraints 分支，避免重复
        cols = _parse_index_columns(sql, expressions)
        if not cols:
            continue
        targets.append({"table": str(table_name), "name": str(index_name),
                        "columns": cols, "kind": "secondary"})

    try:
        pk_rows = conn.execute(
            "SELECT constraint_name, table_name, constraint_column_names "
            "FROM duckdb_constraints() "
            "WHERE constraint_type = 'PRIMARY KEY'").fetchall()
    except Exception:  # noqa: BLE001
        pk_rows = []
    for cname, table_name, colnames in pk_rows:
        cols = _as_column_list(colnames)
        if not cols:
            continue
        targets.append({"table": str(table_name), "name": str(cname),
                        "columns": cols, "kind": "primary"})

    # 跳过 0 行表（按实际 count 判断，不信任 estimated_size 的近似值）
    nonempty: dict[str, bool] = {}

    def _nonempty(table: str) -> bool:
        if table not in nonempty:
            try:
                nonempty[table] = int(conn.execute(
                    f"SELECT count(*) FROM {_quote_ident(table)}"
                ).fetchone()[0]) > 0
            except Exception:  # noqa: BLE001 - 取不到行数按「空」处理（宁可漏报不误报）
                nonempty[table] = False
        return nonempty[table]

    targets = [t for t in targets if _nonempty(t["table"])]
    targets.sort(key=lambda t: (t["table"], t["kind"], t["name"]))
    return targets


def _column_counts(conn, table: str, column: str) -> dict:
    """真值基准：``SELECT col, count(*) FROM t GROUP BY col`` → ``{value: count}``。

    无过滤谓词（天然免疫 filter_pushdown），比逐值 ``trim(col) = ?`` 更快更稳。
    跳过 NULL key（NULL 不参与等值对照）。
    """
    rows = conn.execute(
        f"SELECT {_quote_ident(column)} AS k, count(*) AS c "
        f"FROM {_quote_ident(table)} GROUP BY {_quote_ident(column)}").fetchall()
    out: dict = {}
    for k, c in rows:
        if k is None:
            continue
        out[k] = int(c)
    return out


def probe_all_indexes(conn, sample_size: int = 30, targets=None) -> dict:
    """只读探针：对全库**所有带索引的表/列**做「等值查 vs 全扫真值」对照。

    真值基准用 :func:`_column_counts`（``GROUP BY col``，无 WHERE，免疫
    pushdown）；逐值用确定性采样（见 :func:`_sample_keys`：频次降序 top-N +
    升序 / 降序各 5 个极值，按出现顺序去重，跳过 NULL）。对每个采样值比较
    ``count(*) WHERE col = ?`` 与真值，不等即 mismatch（见
    :func:`compare_value_counts`）。

    ⚠ 与 :func:`probe_pk_index_consistency` 一样，必须跑在**默认优化器**的
    裸只读连接上（不能走禁用 filter_pushdown 的 ``get_connection()``，
    否则 zone-map 丢行被掩盖 → 漏报）。

    :param conn: 只读 DuckDB 连接。
    :param sample_size: 每列频次采样条数，默认 30。
    :param targets: :func:`list_index_targets` 的结果；``None`` 时自动枚举。
        每个索引目标会按列**展开**成 ``(table, column)`` 单元：多列索引 → 多个
        单元；主键与次要索引覆盖同一列 → 各出现一个单元（由 ``name`` / ``kind``
        标识），**不做跨索引去重**，以便每个索引都可见。
    :return: dict::

            {
              "ok": bool,               # 无 mismatch → True
              "checked_targets": int,   # 完成逐值对照的 (table,column) 单元数
              "checked_values": int,    # 实际对照的采样值总数
              "mismatches": [{"table","column","value","eq","truth"}],
              "skipped":    [{"table","column","reason"}],
              "targets":    [{"table","column","name","kind"}],
            }

        **不变量**：``checked_targets + len(目标级 skipped) == len(targets)``，
        其中「目标级 skipped」= **不含** ``value`` 键的条目。``skipped`` 里还可能
        带 ``value`` 键的**值级**缺口（如 NaN 无法用等值谓词匹配，见
        :func:`split_unmatchable_keys`），它们不参与该等式。
        不支持的类型（LIST/STRUCT 的 GROUP BY 会报错）、全 NULL 列、标识符
        异常等一律进 ``skipped`` 并带 reason，**不抛异常、不误报 mismatch**。
    """
    sample_size = max(0, int(sample_size))
    if targets is None:
        targets = list_index_targets(conn)

    # 把「索引目标」展平成「(table, column) 探测单元」——**每个索引目标的每一列
    # 各算一个单元**。不做跨索引去重：本库 11 个次要索引里有 10 个的列与主键列
    # 重合，若按 (table,column) 去重它们会在 targets 里「消失」；保留下来才能
    # 让每个索引都被显式覆盖与呈现（同一列被主键与次要索引同时覆盖时，会出现
    # 多个单元，各由 name/kind 标识）。
    units: list[dict] = []
    for t in targets:
        table = t.get("table")
        for col in (t.get("columns") or []):
            units.append({"table": table, "column": col,
                          "name": t.get("name"), "kind": t.get("kind")})

    mismatches: list[dict] = []
    skipped: list[dict] = []
    checked_values = 0
    checked_targets = 0

    for u in units:
        table = u["table"]
        column = u["column"]
        try:
            baseline = _column_counts(conn, table, column)
            sampled = _sample_keys(conn, _quote_ident(table),
                                   _quote_ident(column), sample_size)
        except Exception as exc:  # noqa: BLE001 - 不支持的类型等按 skipped 处理
            skipped.append({"table": table, "column": column,
                            "reason": str(exc)})
            continue

        values, nan_count = split_unmatchable_keys(sampled)
        if nan_count:
            # **值级**缺口（不是目标级）：NaN 无法用等值谓词匹配 —— 显式记录，
            # 不再像旧实现那样被 `v not in baseline` 静默丢掉。
            skipped.append({"table": table, "column": column, "value": "NaN",
                            "reason": f"{nan_count} 个 NaN 无法用等值谓词匹配"})
        if not values:
            skipped.append({"table": table, "column": column,
                            "reason": "no non-null keys"})
            continue

        samples: list[dict] = []
        for v in values:
            if v not in baseline:
                # 建不出真值（类型异常等）→ 跳过，绝不按 0 误报
                continue
            eq = int(conn.execute(
                f"SELECT count(*) FROM {_quote_ident(table)} "
                f"WHERE {_quote_ident(column)} = ?", [v]).fetchone()[0])
            samples.append({"table": table, "column": column,
                            "value": v, "eq": eq, "truth": baseline[v]})
            checked_values += 1

        mismatches.extend(compare_value_counts(samples))
        checked_targets += 1

    return {
        "ok": not mismatches,
        "checked_targets": checked_targets,
        "checked_values": checked_values,
        "mismatches": mismatches,
        "skipped": skipped,
        "targets": units,
    }


def _connect_readonly(db_path):
    """打开只读 DuckDB 连接。

    :param db_path: 库文件路径。
    :return: ``(conn, None)`` 成功；``(None, 错误信息字符串)`` 失败
        （库不存在 / 被其它进程独占等）。
    """
    import duckdb
    try:
        return duckdb.connect(str(db_path), read_only=True), None
    except Exception as exc:  # noqa: BLE001 - 需把原因原样回报给用户
        return None, str(exc)


# ─────────────────────────── 退出码 / 摘要 ───────────────────────────

def bloat_exceeded(result: dict, max_free_pct: float) -> bool:
    """判断死块比例是否超阈。

    :param result: ``check_index_integrity`` 返回的 dict（含 ``db_size``）。
    :param max_free_pct: 阈值（百分比）。free_pct **严格大于** 此值才算超阈。
    :return: ``free_pct`` 存在且严格大于阈值 → True；
             ``free_pct`` 为 None / ``db_size`` 缺失或为 None → False。
    """
    fp = (result.get("db_size") or {}).get("free_pct")
    if fp is None:
        return False
    return fp > max_free_pct


def evaluate_exit_code(result: dict, max_free_pct: float,
                       *, bloat_alert: bool = True,
                       pk_result: dict | None = None,
                       index_result: dict | None = None,
                       write_result: dict | None = None) -> int:
    """按体检结果决定进程退出码。

    优先级（显式按序判断）：**2 > 5 > 4 > 3 > 0**。

    * ``2``：``result["ok"]`` 为 False（等值查不一致 / 体检本身失败）；
    * ``5``：**写侧探针确认索引损坏**（``write_result["ok"] is False``）——
      在库副本上跑幂等 ``UPDATE`` 时 ``COMMIT`` 抛
      ``Failed to delete all rows from index``。这是**读侧完全看不见**的
      ART 索引损坏（见 tools/index_write_probe.py），严重度高于 4；
    * ``4``：**任一索引与数据不一致** —— 主键探针（``pk_result``）或全库索引
      探针（``index_result``）报 ``ok=False``；
    * ``3``：索引一致但死块超阈（``bloat_alert`` 开启且 free_pct 严格超阈）；
    * ``0``：以上都不命中。

    :param result: ``check_index_integrity`` 返回的 dict。
    :param max_free_pct: 死块比例阈值（百分比），透传给 :func:`bloat_exceeded`。
    :param bloat_alert: 是否开启死块告警；False 时不死块判定。
    :param pk_result: :func:`probe_pk_index_consistency` 的返回；``None``
        （探针关闭或库不可达）时不参与判定，保持旧行为。
    :param index_result: :func:`probe_all_indexes` 的返回；``None``
        （探针关闭或库不可达）时不参与判定。
    :param write_result: :func:`tools.index_write_probe.probe_index_write_path`
        的返回；``None``（探针关闭）或 ``ok`` 为 ``None``（探针未能运行）
        时**不参与判定**，不改变退出码。
    :return: 0 / 2 / 3 / 4 / 5，取命中里优先级最高者。
    """
    if not result.get("ok"):
        return 2
    if write_result is not None and write_result.get("ok") is False:
        return 5
    if pk_result is not None and not pk_result.get("ok", True):
        return 4
    if index_result is not None and not index_result.get("ok", True):
        return 4
    if bloat_alert and bloat_exceeded(result, max_free_pct):
        return 3
    return 0


def _print_db_unavailable(exc: Exception, db_path) -> None:
    """打印「库打不开 / 体检失败」的中文提示（优雅降级，不崩）。"""
    print("=== DuckDB 等值查完整性自检（等值查 vs 范围查）===")
    print(f"  ✗ 无法读取库文件：{db_path}")
    print(f"    原因：{exc}")
    print("     若库正被 Streamlit 等应用独占（File is already open / "
          "另一个程序正在使用此文件），请先关闭该应用再重跑。")
    print("     退出码 2（体检本身失败）。")


def _print_pk_unavailable(reason) -> None:
    """打印「主键索引探针未能运行」的提示（不改退出码）。"""
    print(f"  ⚠ 主键索引探针未能运行：{reason}")
    print("    （库被独占或不存在时按「不可用」处理，不改变退出码。）")


def _print_index_unavailable(reason) -> None:
    """打印「全库索引探针未能运行」的提示（不改退出码）。"""
    print(f"  ⚠ 全库索引探针未能运行：{reason}")
    print("    （库被独占或不存在时按「不可用」处理，不改变退出码。）")


def _print_write_unavailable(reason) -> None:
    """打印「写侧索引探针未能运行」的提示（不改退出码）。"""
    print(f"  ⚠ 写侧索引探针未能运行：{reason}")
    print("    （库被独占 / 磁盘不足 / 模块缺失时按「不可用」处理，不改变退出码。）")


def _load_write_probe_module():
    """按文件路径加载同目录的 ``tools/index_write_probe.py``。

    ``tools/`` 不是 Python 包（无 ``__init__.py``），且本 CLI 自身常被测试以
    ``spec_from_file_location`` 按路径加载，因此这里也用 importlib 按路径加载，
    避免依赖 ``sys.path`` 与包结构。

    :return: 模块对象；文件缺失或加载失败 → ``None``（调用方按「不可用」降级）。
    """
    import importlib.util
    path = Path(__file__).resolve().parent / "index_write_probe.py"
    if not path.exists():
        return None
    try:
        spec = importlib.util.spec_from_file_location("index_write_probe", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except Exception:  # noqa: BLE001 - 加载失败按不可用降级，不影响退出码
        return None


def _run_write_probe(db_path, args) -> dict:
    """跑写侧索引探针并**归一化**结果（任何失败都降级为 ``ok=None``）。

    写侧探针只在**库副本**上执行写操作（见 tools/index_write_probe.py），
    从不对生产库写入；因需复制整个库文件，本 CLI 默认**关闭**它。

    :return: 探针结果 dict（含 ``ok`` / ``error`` 等）；模块缺失、参数错误或
        任何异常时返回 ``{"ok": None, "error": <原因>}`` —— **不改退出码**。
    """
    module = _load_write_probe_module()
    if module is None:
        return {"ok": None, "error": "未找到 tools/index_write_probe.py（探针不可用）"}
    try:
        return module.probe_index_write_path(
            db_path,
            sample_size=args.write_probe_sample,
            workdir=(args.write_probe_workdir or None),
            keep_copy=args.write_probe_keep_copy,
        )
    except ValueError as exc:
        # 安全护栏：副本路径 == 源库 → 探针拒绝执行（绝不写生产库）
        return {"ok": None, "error": f"探针参数错误（已拒绝执行）：{exc}"}
    except Exception as exc:  # noqa: BLE001 - 任何意外都降级，不改变退出码
        return {"ok": None, "error": f"探针执行失败：{exc}"}


def _print_summary(r: dict, max_free_pct: float,
                   bloat_alert: bool = True,
                   pk_result: dict | None = None,
                   index_result: dict | None = None,
                   write_result: dict | None = None) -> None:
    """打印人类可读摘要。

    :param r: ``check_index_integrity`` 返回的 dict。
    :param max_free_pct: 死块比例阈值（百分比）。
    :param bloat_alert: 是否开启死块告警。
    :param pk_result: 主键索引探针返回；None 表示未运行。
    :param index_result: 全库索引探针返回；None 表示未运行。
    :param write_result: 写侧索引探针返回；None 表示未运行。
    """
    ds = r.get("db_size") or {}
    fp = ds.get("free_pct")
    bloat = bloat_alert and bloat_exceeded(r, max_free_pct)
    pk_bad = pk_result is not None and not pk_result.get("ok")
    idx_bad = index_result is not None and not index_result.get("ok")
    # 🔴 只有「探针真跑了且判定为坏」才算坏；ok=None（未能运行）不算。
    write_bad = write_result is not None and write_result.get("ok") is False

    print("=== DuckDB 等值查完整性自检（等值查 vs 范围查）===")
    print(f"  检查时间  : {r.get('checked_at')}")
    print(f"  daily_kline 总行数 : {r.get('total_rows'):,}")
    print(f"  库体积块信息 : total={ds.get('total_blocks')} "
          f"used={ds.get('used_blocks')} free={ds.get('free_blocks')} "
          f"free_pct={fp}%")
    if bloat:
        print(f"  ⚠ free_pct={fp}% 超过阈值 {max_free_pct}%（死块偏多）→ "
              f"建议 python tools/compact_duckdb.py")

    for label, cnt_key, bad_key in (
            ("symbol", "checked_symbols", "bad_symbols"),
            ("trade_date", "checked_dates", "bad_dates")):
        bad = r.get(bad_key) or []
        flag = "✓ 一致" if not bad else f"✗ {len(bad)} 个不一致"
        print(f"  {label:<11} 抽样 {r.get(cnt_key):>4} 个 → {flag}")

    for label, bad_key in (("symbol", "bad_symbols"),
                           ("trade_date", "bad_dates")):
        bad = r.get(bad_key) or []
        if not bad:
            continue
        print(f"  ── {label} 不一致明细（最多 {_MAX_LIST} 条）:")
        for b in bad[:_MAX_LIST]:
            print(f"     {b['value']}: eq={b['eq']} range={b['range']} "
                  f"（丢 {b['range'] - b['eq']} 行）")
        if len(bad) > _MAX_LIST:
            print(f"     … 另有 {len(bad) - _MAX_LIST} 条")

    if pk_result is not None:
        wt = pk_result.get("whole_table") or {}
        flag = "✓ 一致" if not pk_bad else f"✗ {len(pk_result.get('mismatches') or [])} 个不一致"
        print(f"  主键索引探针 : 全表 eq={wt.get('eq')} full={wt.get('full')} "
              f"采样 {pk_result.get('checked')} 个 → {flag}")
        if pk_bad:
            for m in (pk_result.get("mismatches") or [])[:_MAX_LIST]:
                print(f"     {m['symbol']}: eq={m['eq']} full={m['full']} "
                      f"（丢 {m['diff']} 行）")

    if index_result is not None:
        units = index_result.get("targets") or []
        imm = index_result.get("mismatches") or []
        flag = "✓ 全一致" if not imm else f"✗ {len(imm)} 处不一致"
        print(f"  全库索引探针 : {index_result.get('checked_targets')} 个目标列 / "
              f"{index_result.get('checked_values')} 个采样值 → {flag}")
        bad_keys = {(m["table"], m["column"]) for m in imm}
        for u in units:
            mark = "✗" if (u["table"], u["column"]) in bad_keys else "✓"
            print(f"     {mark} {u['table']}.{u['column']} "
                  f"({u['kind']}, {u['name']})")
        for m in imm[:_MAX_LIST]:
            print(f"     ✗ {m['table']}.{m['column']} = {m['value']}: "
                  f"eq={m['eq']} truth={m['truth']}（差 {m['truth'] - m['eq']}）")
        if len(imm) > _MAX_LIST:
            print(f"     … 另有 {len(imm) - _MAX_LIST} 处不一致")
        skipped = index_result.get("skipped") or []
        if skipped:
            print(f"     （跳过 {len(skipped)} 个目标列，见 --json 的 skipped 字段）")

    if write_result is not None:
        wc = write_result.get("corrupt") or []
        wl = write_result.get("clean") or []
        if write_result.get("ok") is None:
            print(f"  写侧索引探针 : ⚠ 未能运行（{write_result.get('error')}）"
                  f"→ 不改退出码")
        else:
            flag = "✓ 全部 COMMIT 成功" if not wc else f"✗ {len(wc)} 个 key 的 COMMIT 失败"
            print(f"  写侧索引探针 : 副本上跑 {len(wl) + len(wc)} 个用例"
                  f"（{len(wl)} 健康 / {len(wc)} 损坏）→ {flag}")
            for c in wc[:_MAX_LIST]:
                print(f"     ✗ {c['table']}.{c['column']} = {c['key']}: "
                      f"{c.get('error')}")
            if len(wc) > _MAX_LIST:
                print(f"     … 另有 {len(wc) - _MAX_LIST} 个")

    if r.get("ok"):
        if write_bad:
            print("\n结论：✗ 写侧探针确认 ART 索引损坏（COMMIT 时删不掉索引项）"
                  "→ 退出码 5。")
            print("      这是**读侧完全看不见**的损坏 —— 修法："
                  "DROP INDEX <name>; 再按原 DDL CREATE INDEX 重建，零数据风险。")
        elif pk_bad or idx_bad:
            print("\n结论：✗ 索引/主键与数据不一致（等值查 < 全扫）→ 退出码 4。")
            print("      疑似坏 ART 索引 / zone-map 失配 —— 建议在下次同步前"
                  "重建库文件或压缩回收（python tools/compact_duckdb.py）。")
        elif bloat:
            print("\n结论：✓ 等值查与范围查一致；⚠ 但死块偏多（free_pct 超阈）"
                  "→ 退出码 3，建议 python tools/compact_duckdb.py 回收空间。")
        else:
            print("\n结论：ok ✓  等值查与范围查完全一致，未发现静默丢行。")
    else:
        print("\n结论：✗ 不一致！疑似 filter_pushdown 静默丢行复发。")
        print("      先确认 get_connection() 中的 "
              "SET disabled_optimizers='filter_pushdown' 仍生效；")
        print("      若已生效仍不一致，考虑重建库文件（tools/rebuild_kline_from_tdx.py 等）。")
        print("      退出码 2（等值查不一致优先于 写侧探针 / 索引 / 死块告警）。")


def main(argv=None) -> int:
    """CLI 入口：返回 0 / 2 / 3 / 4 / 5（见模块 docstring 退出码表）。"""
    ap = argparse.ArgumentParser(
        description="DuckDB 等值查静默丢行 + 主键索引一致性自检（只读）")
    ap.add_argument("--sample", type=int, default=200,
                    help="symbol / trade_date 各抽样个数（默认 200）")
    ap.add_argument("--json", action="store_true",
                    help="以 JSON 输出完整结果（机器可读）")
    ap.add_argument("--db", default="",
                    help="体检指定库文件（默认使用生产库 config.DB_PATH）")
    ap.add_argument("--max-free-pct", type=float, default=_FREE_PCT_HINT,
                    help=f"死块告警阈值，free_pct 严格大于此值 → 退出码 3"
                         f"（默认 {_FREE_PCT_HINT}）")
    ap.add_argument("--no-bloat-alert", action="store_true",
                    help="关闭死块告警（不再返回 3）")
    ap.add_argument("--pk-probe", dest="pk_probe", action="store_true",
                    default=True,
                    help="开启主键索引一致性探针（默认开启）")
    ap.add_argument("--no-pk-probe", dest="pk_probe", action="store_false",
                    help="关闭主键索引一致性探针（不再返回 4）")
    ap.add_argument("--pk-sample", type=int, default=20,
                    help="主键探针频次采样条数（默认 20）")
    ap.add_argument("--index-probe", dest="index_probe", action="store_true",
                    default=True,
                    help="开启全库索引一致性探针（默认开启）")
    ap.add_argument("--no-index-probe", dest="index_probe", action="store_false",
                    help="关闭全库索引一致性探针（不再因次要索引不一致返回 4）")
    ap.add_argument("--index-sample", type=int, default=30,
                    help="全库索引探针每列频次采样条数（默认 30）")
    ap.add_argument("--fix-secondary", action="store_true",
                    help="索引探针发现**二级索引**不一致时，自动 DROP+CREATE 重建并复探；"
                         "**主键索引不自动重建**（真损坏须人工）。默认关闭。")
    ap.add_argument("--write-probe", dest="write_probe", action="store_true",
                    default=False,
                    help="开启写侧索引探针：在**库副本**上跑幂等 UPDATE，抓"
                         "「读侧完全看不见」的 ART 索引损坏；因需复制整个库文件，"
                         "默认关闭 → 命中返回 5")
    ap.add_argument("--write-probe-sample", type=int, default=5,
                    help="写侧探针每目标按频次采样的 key 条数（默认 5）")
    ap.add_argument("--write-probe-workdir", default="",
                    help="写侧探针副本目录（默认 <库目录>/_idxprobe，与库同盘）")
    ap.add_argument("--write-probe-keep-copy", action="store_true",
                    help="保留写侧探针的库副本（默认跑完即删）")
    args = ap.parse_args(argv)

    import data.database as dbmod
    if args.db:
        # 覆盖模块级 DB_PATH（get_connection 引用同一全局）
        dbmod.DB_PATH = Path(args.db)
    db_path = dbmod.DB_PATH

    # 1) 索引探针必须**先跑**，且用默认优化器的干净只读连接。
    #    原因：check_index_integrity 经 get_connection() 会缓存一条
    #    read_only=False 的连接且不会真正 close（_SharedConnection.close 为
    #    no-op），此后无法再以 read_only=True（不同 config）打开同一文件；
    #    且 get_connection() 禁用了 filter_pushdown，会**掩盖** zone-map 丢行
    #    （详见 probe_pk_index_consistency docstring）。
    #    主键探针与全库索引探针**共用同一条**裸只读连接。
    pk_result = None
    index_result = None
    if args.pk_probe or args.index_probe:
        conn, err = _connect_readonly(db_path)
        if conn is None:
            # --json 模式下不得往 stdout 混入人类可读文本（会破坏可解析性）
            if not args.json:
                if args.pk_probe:
                    _print_pk_unavailable(err)
                if args.index_probe:
                    _print_index_unavailable(err)
        else:
            try:
                if args.pk_probe:
                    try:
                        pk_result = probe_pk_index_consistency(
                            conn, sample_size=args.pk_sample)
                    except Exception as exc:  # noqa: BLE001 - 探针失败按不可用处理
                        if not args.json:
                            _print_pk_unavailable(str(exc))
                        pk_result = None
                if args.index_probe:
                    try:
                        index_result = probe_all_indexes(
                            conn, sample_size=args.index_sample)
                    except Exception as exc:  # noqa: BLE001 - 探针失败按不可用处理
                        if not args.json:
                            _print_index_unavailable(str(exc))
                        index_result = None
            finally:
                conn.close()

    # 1b) 可选自愈：**只**重建二级索引（主键不自动修）。
    #     动机：2026-10-20 / 10-21 / 10-22 连续三次因二级 ART 索引局部损坏，
    #     (0.5) 步 hard-fail → 整条同步链跳过 → 当日无数据入库 → 邮件不发。
    #     这里把「整链停摆」降级为「重建一条索引后继续」；主键不一致仍然 fail。
    if (args.fix_secondary and index_result is not None
            and not index_result.get("ok")):
        fix = rebuild_secondary_indexes(
            db_path, index_result.get("mismatches") or [])
        if not args.json:
            if fix["rebuilt"]:
                print(f"[fix] 已重建二级索引 {len(fix['rebuilt'])} 个: "
                      f"{', '.join(fix['rebuilt'])}")
            if fix["skipped_primary"]:
                print("[fix] 主键索引不自动重建（需人工复核）: "
                      f"{', '.join(fix['skipped_primary'])}")
            for e in fix["errors"][:5]:
                print(f"[fix] 重建失败: {e}")
        if fix["rebuilt"]:
            conn2, err2 = _connect_readonly(db_path)
            if conn2 is not None:
                try:
                    index_result = probe_all_indexes(
                        conn2, sample_size=args.index_sample)
                    if not args.json and index_result.get("ok"):
                        print("[fix] 复探通过：索引与数据已一致")
                finally:
                    conn2.close()
            else:
                if not args.json:
                    _print_index_unavailable(err2)

    # 2) 写侧索引探针（可选，默认关闭）。
    #    🔴 **必须放在 check_index_integrity 之前**：后者经 get_connection() 缓存
    #    一条 read_only=False 的连接，而其 close() 是 no-op（进程退出前不释放）；
    #    本进程随后 shutil.copy2 库文件会直接
    #    `WinError 32 另一个程序正在使用此文件`（2026-10-16 实测），故顺序不可换。
    #    探针只**读**源库（仅复制文件），绝不对生产库写入；每个用例跑在独立子进程
    #    （COMMIT-FATAL 会使 DuckDB 实例失效，文件本身无损）。
    write_result = None
    if args.write_probe:
        write_result = _run_write_probe(db_path, args)
        if write_result.get("ok") is None and not args.json:
            _print_write_unavailable(write_result.get("error"))

    # 3) 最后跑「等值查 vs 范围查」体检。
    try:
        result = dbmod.check_index_integrity(sample=args.sample)
    except Exception as exc:  # noqa: BLE001 - 库被独占 / 损坏时优雅降级
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc),
                              "db_path": str(db_path)},
                             ensure_ascii=False, indent=2))
        else:
            _print_db_unavailable(exc, db_path)
        return 2

    if args.json:
        # 在体检结果之上追加死块 / 主键索引判定，便于调度/CI 直接消费；
        # 不改 data.database.check_index_integrity 的返回结构。
        out = dict(result)
        out["free_pct_limit"] = args.max_free_pct
        out["bloat_exceeded"] = bloat_exceeded(result, args.max_free_pct)
        out["pk_index"] = pk_result
        out["index_probe"] = index_result
        out["write_probe"] = write_result
        print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    else:
        _print_summary(result, args.max_free_pct,
                       bloat_alert=not args.no_bloat_alert,
                       pk_result=pk_result,
                       index_result=index_result,
                       write_result=write_result)

    return evaluate_exit_code(result, args.max_free_pct,
                              bloat_alert=not args.no_bloat_alert,
                              pk_result=pk_result,
                              index_result=index_result,
                              write_result=write_result)


if __name__ == "__main__":
    raise SystemExit(main())
