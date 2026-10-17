"""DuckDB 索引「写侧」探针：检测一种**读侧完全看不见**的索引损坏。

背景（Lead 实测确认，2026-10-16）
--------------------------------
``lhb_daily`` 的次要索引 ``idx_lhb_date`` 处于**按 key 局部损坏**状态：在**库副本**上执行

    BEGIN;
    UPDATE lhb_daily SET trade_date = trade_date WHERE trade_date = '2026-09-30';
    COMMIT;

会在 **``COMMIT``** 抛::

    _duckdb.FatalException: FATAL Error: Invalid Input Error:
    Failed to delete all rows from index. Only deleted 0 out of 66 rows.

而同一索引换 key ``'2026-10-09'`` 则 ``COMMIT`` 正常。

🔴 为什么必须做「写侧」探针（读侧看不见）
------------------------------------
* 本库这些表都很小：等值查实际走 ``SEQ_SCAN``（``EXPLAIN`` 实测），根本不碰二级 ART 索引；
* ``data/database.py::get_connection()`` 还会 ``SET disabled_optimizers='filter_pushdown'``，
  把 zone-map 丢行信号一并抹平。
⇒ 只有「真的去写这个索引」（UPDATE 会让 DuckDB 删除并重插索引项）才能暴露它。
   ``tools/check_db_integrity.py::probe_pk_index_consistency`` 抓的是**主键**的
   「等值查 vs 全扫」不一致，与本探针**互补**、不重叠。

🔴 FATAL 之后该 DuckDB 实例即失效
--------------------------------
``COMMIT`` 一旦 FATAL，该实例后续任何操作都会报
``database has been invalidated because of a previous fatal error. The database must be
restarted prior to being used again.``；但**文件本身无损**（事务回滚，reopen 行数不变）。
⇒ 本探针**每个用例都在独立子进程里跑**，一个用例被 FATAL 打死不影响其余用例。

幂等 / 非破坏
-------------
索引健康时 ``UPDATE t SET col = col WHERE col = ?`` 的 ``COMMIT`` 成功，且**数据语义逐字节
不变**（实测 hash 不变）。故本探针是**非破坏性**的：它只做「写回原值」的幂等 UPDATE，
**绝不 ``DELETE`` / ``INSERT``**。

安全护栏（均有测试覆盖）
------------------------
1. 解析后的副本路径若等于源库路径 → **立刻 ``raise ValueError``**（见 :func:`resolve_copy_path`）；
2. 任何情况下**不得对源库执行任何写语句**：源库只被「读文件」（:func:`shutil.copy2`），
   所有写操作（``CHECKPOINT`` / ``UPDATE``）只发生在**副本**上，且子进程拿到的永远是副本路径；
3. 只发幂等 ``UPDATE``，**绝不 ``DELETE``**（见 :func:`build_probe_statements`）。

关于「为什么不先 CHECKPOINT 源库再复制」
--------------------------------------
任务书里的复现前提是「先对源库 ``CHECKPOINT``，再复制 ``.duckdb``（若存在 ``<db>.wal`` 一并
复制）」。但本仓铁律是**生产库只读**、且验收要求「生产库 mtime 未变」——对源库 ``CHECKPOINT``
属于对生产库的**写操作**。本探针改为：**先按文件复制（``.duckdb`` + 若存在的 ``.wal``），
再对副本 ``CHECKPOINT``**。两者效果等价（副本同样自洽、索引损坏按字节保留），
而源库全程**一字节未改**（mtime/大小不变，有测试断言）。

用法
----
    python tools/index_write_probe.py --db data_cache/stock_system.duckdb
    python tools/index_write_probe.py --db <path> --sample 5 --json
    python tools/index_write_probe.py --db <path> --workdir D:/idxprobe_tmp --keep-copy

退出码
------
    0  健康（所有用例 ``COMMIT_OK``）
    1  确认索引损坏（有用例 ``COMMIT`` 抛 ``FATAL``）
    2  探针无法运行（库不存在 / 被独占 / 磁盘不足 / 无目标 / 用例全部无定论）

    ``--json`` 时 stdout **只含**合法 JSON（人类可读摘要仅在非 ``--json`` 时打印）。

子进程定论标记（stdout 单行）
------------------------------
    ``COMMIT_OK``          幂等 UPDATE 的 ``COMMIT`` 成功（该 key 的写路径健康）
    ``FATAL:<msg>``        **只有** DuckDB ``FatalException`` 才算「确认索引损坏」
                           （该类异常会作废整个 DuckDB 实例，故每个用例单独起子进程）
    ``ERROR:<类型>: <msg>`` 其它异常（Binder / Catalog / Constraint…）—— **不计入损坏**，
                           归入 ``skipped``，避免把「目标/SQL 写错」误报成「索引损坏」
    ``TIMEOUT:<msg>``      超时，同样归入 ``skipped``

"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import date, datetime
from pathlib import Path

# 升序 / 降序各补的极值 key 条数（与 tools/check_db_integrity.py 的 _PK_EDGE 保持一致）。
_EDGE = 5
# 默认副本文件名（与源库同目录时用；由 resolve_copy_path 解析）。
_DEFAULT_COPY_NAME = "idxprobe_copy.duckdb"
# 子进程输出的定论标记。
_MARK_OK = "COMMIT_OK"
_MARK_FATAL = "FATAL:"
_MARK_ERROR = "ERROR:"
# 摘要里最多列出的明细条数。
_MAX_LIST = 20
# 磁盘余量安全系数：副本至少需要源库体积的 1.1 倍 + 20 MB。
_DISK_FACTOR = 1.1
_DISK_SLACK = 20 * 1024 * 1024
# targets=None 自动枚举时，是否顺带纳入主键（默认关：主键损坏由
# check_db_integrity 的 pk 探针负责，且纳入会让子进程数翻倍以上）。
# 需要时显式传 targets=... ，或调用 enumerate_targets(conn, include_primary_keys=True)。
_INCLUDE_PRIMARY_KEYS_IN_AUTO = False

# 从 ``CREATE INDEX ... ON <table> (col[, ...])`` 取第一个括号组。
_INDEX_ARGS_RE = re.compile(r"\(([^()]*)\)")

# ─────────────────── 子进程 worker（每个用例一个干净 DuckDB 实例） ───────────────────
#
# 🔴 必须独立子进程：COMMIT 抛 FATAL 会作废整个 DuckDB 实例，同进程内的后续用例全部报
#    「database has been invalidated because of a previous fatal error」。
# 🔴 该源码里**只有幂等 UPDATE**，没有 DELETE / INSERT / DROP（有测试断言）。
_WORKER_SOURCE = r"""
import json
import sys

import duckdb

payload = json.loads(sys.argv[1])
con = duckdb.connect(payload["db"])
try:
    for stmt in payload["statements"]["setup"]:
        con.execute(stmt)
    con.execute(payload["statements"]["update"], [payload["key"]])
    con.execute(payload["statements"]["commit"])
    print("COMMIT_OK")
except duckdb.FatalException as exc:
    # 🔴 只有 DuckDB 的 FatalException 才算「索引损坏」（真实报文见模块 docstring）。
    print("FATAL:" + str(exc).replace("\n", " "))
except Exception as exc:
    # Binder / Catalog / Constraint 等非致命异常是 SQL或目标问题，报 ERROR
    # 交由调用方计入 skipped —— **不得**误报成「索引损坏」。
    print("ERROR:" + type(exc).__name__ + ": " + str(exc).replace("\n", " "))
finally:
    try:
        con.close()
    except Exception:
        pass
"""


# ───────────────────────────── 纯函数层（不碰 IO） ─────────────────────────────

def build_probe_statements(table: str, column: str) -> dict:
    """构造单个用例的 SQL（**纯函数**，便于测试直接断言「绝不 DELETE」）。

    返回::

        {
          "setup":  ["SET disabled_optimizers='filter_pushdown'", "BEGIN"],
          "update": 'UPDATE "<t>" SET "<c>" = "<c>" WHERE "<c>" = ?',
          "commit": "COMMIT",
        }

    * ``setup`` 逐条执行、无参数（``SET`` 与生产连接同款止血配置；``BEGIN`` 开事务）；
    * ``update`` 是**幂等**UPDATE（写回原值），单个 ``?`` 参数在 worker 侧绑定；
    * ``commit`` **必须是** ``COMMIT`` —— 实测用 ``ROLLBACK`` 收尾会**漏检**该 FATAL
      （GT 已确认），故此处写死。

    ⚠ 只生成 ``UPDATE``，**绝不生成 ``DELETE`` / ``INSERT``**（安全护栏）。
    """
    t = f'"{table}"'
    c = f'"{column}"'
    return {
        "setup": ["SET disabled_optimizers='filter_pushdown'", "BEGIN"],
        "update": f"UPDATE {t} SET {c} = {c} WHERE {c} = ?",
        "commit": "COMMIT",
    }


def classify_write_probe(results: list[dict]) -> dict:
    """纯函数：把逐用例结果判成 ``corrupt`` / ``clean``（不碰 IO，便于单测喂数字）。

    :param results: ``[{"table":.., "column":.., "key":.., "result":..}, ...]``，
        ``result`` 形如 ``"COMMIT_OK"`` / ``"FATAL:<msg>"`` / 其它（超时、子进程异常）。
    :return::
            {
              "ok": bool,                     # 没有一条 FATAL → True（空输入亦为 True）
              "corrupt": [{"table","column","key","error"}],
              "clean":   [{"table","column","key","result":"COMMIT_OK"}],
            }

    规则：``result == "COMMIT_OK"`` → ``clean``；``result`` 以 ``"FATAL:"`` 开头 → ``corrupt``。
    ⚠ 两者都不是（如 ``"TIMEOUT:.."`` / ``"ERROR:.."``）的条目**不计入** ``corrupt``/``clean``
    —— 它们不是「确认损坏」，由调用方计入 ``skipped``。
    """
    corrupt: list[dict] = []
    clean: list[dict] = []
    for r in results:
        res = str(r.get("result", ""))
        ident = {"table": r.get("table"), "column": r.get("column"),
                 "key": r.get("key")}
        if res == _MARK_OK:
            clean.append({**ident, "result": _MARK_OK})
        elif res.startswith(_MARK_FATAL):
            corrupt.append({**ident, "error": res})
    return {"ok": not corrupt, "corrupt": corrupt, "clean": clean}


# Windows 扩展长度 / 设备路径前缀。``Path.resolve()`` **会保留**它们，于是同一个文件
# 会出现「带前缀」与「不带前缀」两种字符串形式 —— 纯字符串比较的护栏会被绕过
# （M13-B2 实测：``Path(r"\\?\D:\…\X.duckdb").resolve()`` 仍带前缀，与归一化的 dst
# 不相等 ⇒ 护栏放行 ⇒ finally 把**源库**删掉）。
_EXTENDED_PREFIXES = ("\\\\?\\", "\\\\.\\")
# 非文件名取值（`Path("..").name == ".."` 让旧校验失效）。
_BAD_COPY_NAMES = frozenset({"", ".", ".."})


def _normalize_path(p) -> str:
    """归一成**可比较的规范串**：剥 ``\\?\\`` / ``\\.\\`` 前缀 + ``realpath`` + ``normcase``。

    :param p: 任意路径（``str`` / ``Path``）。
    :return: 规范化后的字符串（同一文件的不同写法应得到同一结果）。
    """
    s = str(p)
    # ``\\?\UNC\server\share`` → ``\\server\share``；``\\?\C:\...`` → ``C:\...``。
    for pre in _EXTENDED_PREFIXES:
        while s.startswith(pre):
            s = s[len(pre):]
    if s.startswith("UNC\\"):
        s = "\\\\" + s[4:]
    return os.path.normcase(os.path.realpath(s))


def _same_file(a, b) -> bool:
    """判断 ``a`` / ``b`` 是否指向**同一个文件**（多层判定，任一为真即视为同一）。

    1. 前缀剥离 + ``realpath`` + ``normcase`` 后字符串相等；
    2. 两者都存在时再用 ``os.path.samefile()`` 兜底（覆盖 8.3 短名 / 硬链接 / 大小写）。

    :return: 同一文件 → ``True``；任一层判定失败或无法判定 → ``False``。
    """
    if _normalize_path(a) == _normalize_path(b):
        return True
    try:
        return os.path.samefile(str(a), str(b))
    except OSError:
        return False


def resolve_copy_path(db_path, workdir=None, copy_name: str = _DEFAULT_COPY_NAME) -> Path:
    r"""解析副本路径，并施加**安全护栏**（副本与源库指向同一文件 → ``ValueError``）。

    :param db_path: 源库路径（探针**只读**它）。
    :param workdir: 副本目录；``None`` → ``<源库目录>/_idxprobe``（与源库**同盘**，
        避免跨盘复制把 C 盘塞满）。
    :param copy_name: 副本文件名（必须是**纯文件名**）。
    :return: 副本绝对路径（``Path.resolve()`` 后）。
    :raises ValueError: ``copy_name`` 为空 / ``"."`` / ``".."`` / 含路径分隔符，**或**
        解析后的副本路径与源库路径指向同一文件（含 ``\\?\`` 扩展长度路径、大小写差异、
        8.3 短名等写法）—— 后者会让「在副本上做写操作」变成「在源库上做写操作」，
        必须响亮拒绝。
    """
    name = copy_name if isinstance(copy_name, str) else str(copy_name)
    if name in _BAD_COPY_NAMES or any(ch in name for ch in "/\\:"):
        raise ValueError(
            "copy_name 必须是纯文件名（不得为空 / '.' / '..' / 含路径分隔符或 ':'）："
            f"{copy_name!r}")
    src = Path(db_path).resolve()
    base = Path(workdir).resolve() if workdir is not None else (src.parent / "_idxprobe")
    dst = (base / name).resolve()
    if _same_file(dst, src):
        raise ValueError(
            f"副本路径与源库指向同一文件（{dst}）"
            "—— 探针绝不允许在源库上做写操作，已拒绝执行。")
    return dst


def _jsonable(value):
    """把 DuckDB 取出的 key 值转成 JSON 可序列化、可直接绑定为参数的标量。

    ``date``/``datetime`` → ISO 字符串（实测 DATE/VARCHAR 列都接受字符串参数绑定）；
    其余 ``str``/``int``/``float``/``bool``/``None`` 原样；其它类型 ``str()``。
    """
    if value is None:
        return None
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _parse_first_index_column(sql: str):
    """从索引 DDL 解析**首列**列名（``CREATE INDEX i ON t(a, b)`` → ``"a"``）。

    比 ``duckdb_indexes().expressions``（形如 ``'[trade_date]'``）更稳：后者是内部格式，
    且复合索引会带方括号与逗号。解析不出返回 ``None``（调用方计入 ``skipped``）。
    """
    if not sql:
        return None
    m = _INDEX_ARGS_RE.search(sql)
    if not m:
        return None
    first = m.group(1).split(",")[0].strip().strip('"').strip("'").strip()
    return first or None


# ─────────────────────────────── IO 层 ───────────────────────────────

def enumerate_targets(conn, *, include_primary_keys: bool = _INCLUDE_PRIMARY_KEYS_IN_AUTO):
    """枚举探针目标（确定性顺序）→ ``(targets, skipped)``。

    * **次要索引**：``duckdb_indexes()`` 中 ``NOT is_primary`` 的项，列名从 ``sql`` 解析
      （见 :func:`_parse_first_index_column`），去重；
    * **主键**（``include_primary_keys=True`` 时）：``duckdb_constraints()`` 的
      ``constraint_column_names``（真 LIST）取**首列**；
    * **跳过 0 行表**；跳过无法解析列 / 列在当前表不存在 / 表不可读的项（计入 ``skipped``）；
    * 同一 ``(table, column)`` 只保留首个（避免同名首列的次要索引与主键重复跑）。

    :param conn: 打开在**副本**上的 DuckDB 连接。
    :return: ``(targets, skipped)``，``targets`` 每项
        ``{"table","column","name","kind"}``，``kind`` 为 ``"index"`` / ``"primary_key"``。
    """
    targets: list[dict] = []
    skipped: list[dict] = []
    seen: set = set()
    cache: dict = {}

    def _columns(table: str) -> set:
        if ("cols", table) not in cache:
            try:
                rows = conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'main' AND table_name = ?", [table]).fetchall()
                cache[("cols", table)] = {r[0] for r in rows}
            except Exception:  # noqa: BLE001 - 元数据查不到就当作「无列」，由调用方跳过
                cache[("cols", table)] = set()
        return cache[("cols", table)]

    def _rows(table: str):
        if ("rows", table) not in cache:
            try:
                cache[("rows", table)] = int(
                    conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0])
            except Exception:  # noqa: BLE001 - 表不可读 → None，由调用方计入 skipped
                cache[("rows", table)] = None
        return cache[("rows", table)]

    def _add(table, column, name, kind, why):
        if not table or not column:
            skipped.append({"table": table, "column": column, "reason": why})
            return
        n = _rows(table)
        if n is None:
            skipped.append({"table": table, "column": column, "reason": "表不存在或不可读"})
            return
        if n == 0:
            skipped.append({"table": table, "column": column, "reason": "表 0 行"})
            return
        if column not in _columns(table):
            skipped.append({"table": table, "column": column,
                            "reason": "索引列在当前表中不存在"})
            return
        if (table, column) in seen:
            skipped.append({"table": table, "column": column,
                            "reason": "与先前目标 (table, column) 重复"})
            return
        seen.add((table, column))
        targets.append({"table": table, "column": column, "name": name or "", "kind": kind})

    for table, name, sql in conn.execute(
            "SELECT table_name, index_name, sql FROM duckdb_indexes() "
            "WHERE NOT is_primary ORDER BY table_name, index_name").fetchall():
        _add(table, _parse_first_index_column(sql), name, "index",
             "无法从索引 sql 解析列名")

    if include_primary_keys:
        for table, cols, name in conn.execute(
                "SELECT table_name, constraint_column_names, constraint_name "
                "FROM duckdb_constraints() WHERE constraint_type = 'PRIMARY KEY' "
                "ORDER BY table_name").fetchall():
            col_list = list(cols) if cols else []
            _add(table, col_list[0] if col_list else None, name, "primary_key",
                 "主键无列名")

    return targets, skipped


def sample_keys(conn, table: str, column: str, sample_size: int) -> list:
    """**确定性**采样 key（禁止随机，保证结果可复现）。

    规则（写死，与 ``check_db_integrity._sample_keys`` 同口径）：
      1. 频次最高的 ``sample_size`` 个：``GROUP BY col ORDER BY count(*) DESC, col ASC``；
      2. 再补按 ``col`` **升序**前 :data:`_EDGE`（5）个与**降序**前 :data:`_EDGE`（5）个
         （覆盖极值，避免只看热门 key）；
      3. 三部分**按出现顺序去重**合并；全程跳过 NULL。

    返回值经 :func:`_jsonable` 归一（``date`` → ISO 字符串），可直接 JSON 传子进程并
    作为 SQL 参数绑定。

    :return: key 列表（保持去重后的稳定顺序）。
    """
    t = f'"{table}"'
    c = f'"{column}"'
    picked: list = []
    seen: set = set()

    def _add(rows) -> None:
        for (v,) in rows:
            jv = _jsonable(v)
            if jv is None or jv in seen:
                continue
            seen.add(jv)
            picked.append(jv)

    n = max(0, int(sample_size))
    if n > 0:
        _add(conn.execute(
            f"SELECT {c} FROM {t} WHERE {c} IS NOT NULL GROUP BY {c} "
            f"ORDER BY count(*) DESC, {c} ASC LIMIT ?", [n]).fetchall())
    _add(conn.execute(
        f"SELECT {c} FROM {t} WHERE {c} IS NOT NULL GROUP BY {c} "
        f"ORDER BY {c} ASC LIMIT ?", [_EDGE]).fetchall())
    _add(conn.execute(
        f"SELECT {c} FROM {t} WHERE {c} IS NOT NULL GROUP BY {c} "
        f"ORDER BY {c} DESC LIMIT ?", [_EDGE]).fetchall())
    return picked


def run_case_in_subprocess(db_path, statements: dict, key, timeout: int) -> str:
    """在**独立子进程**中执行一个用例（FATAL 会作废整个 DuckDB 实例，故必须隔离）。

    :param db_path: 目标库文件——调用方保证是**副本**，绝不是源库。
    :param statements: :func:`build_probe_statements` 的返回。
    :param key: 绑到 ``update`` 里那个 ``?`` 的值。
    :param timeout: 单用例超时（秒）。
    :return: ``"COMMIT_OK"`` / ``"FATAL:<msg>"``（DuckDB ``FatalException``）/
        ``"ERROR:<类型>: <msg>"``（其它异常，非「确认损坏」）/ ``"TIMEOUT:<msg>"``。
    """
    payload = {"db": str(db_path), "statements": statements, "key": key}
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _WORKER_SOURCE, json.dumps(payload, default=str)],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired:
        return f"TIMEOUT:超过 {timeout}s 未返回"
    except Exception as exc:  # noqa: BLE001 - 子进程起不来也要给出定论串，不抛
        return f"ERROR:子进程无法启动：{exc}"

    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    fatal = next((ln for ln in lines if ln.startswith(_MARK_FATAL)), None)
    if fatal:
        return fatal
    if any(ln == _MARK_OK for ln in lines):
        return _MARK_OK
    err_line = next((ln for ln in lines if ln.startswith(_MARK_ERROR)), None)
    if err_line:
        return err_line
    err = [ln.strip() for ln in (proc.stderr or "").splitlines() if ln.strip()]
    return f"{_MARK_ERROR}returncode={proc.returncode} {(err[-1] if err else '')}".strip()


def _resolve_requested_targets(conn, targets):
    """校验调用方显式给出的 ``targets`` → ``(targets, skipped)``（表不可读 / 0 行则跳过）。"""
    out: list[dict] = []
    skipped: list[dict] = []
    for item in targets:
        table = (item or {}).get("table")
        column = (item or {}).get("column")
        name = (item or {}).get("name") or ""
        kind = (item or {}).get("kind") or "index"
        if not table or not column:
            skipped.append({"table": table, "column": column,
                            "reason": "目标缺少 table / column"})
            continue
        try:
            n = int(conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0])
        except Exception as exc:  # noqa: BLE001 - 表不可读就跳过并说明
            skipped.append({"table": table, "column": column, "reason": f"表不可读：{exc}"})
            continue
        if n == 0:
            skipped.append({"table": table, "column": column, "reason": "表 0 行"})
            continue
        out.append({"table": table, "column": column, "name": name, "kind": kind})
    return out, skipped


def _plan_cases(conn, targets, sample_size):
    """把 targets 展开成「(目标, key)」用例列表 → ``(cases, skipped)``。

    单个目标采样失败（如显式 targets 给了不存在的列）只跳过该目标并记录原因，
    不影响其余目标（**不得**把这类问题升级成整个探针失败）。
    """
    cases: list[dict] = []
    skipped: list[dict] = []
    for t in targets:
        try:
            keys = sample_keys(conn, t["table"], t["column"], sample_size)
        except Exception as exc:  # noqa: BLE001 - 列不存在等 → 跳过该目标
            skipped.append({"table": t["table"], "column": t["column"],
                            "reason": f"采样失败：{type(exc).__name__}: {exc}"})
            continue
        if not keys:
            skipped.append({"table": t["table"], "column": t["column"],
                            "reason": "采样为空（该列全 NULL 或表空）"})
            continue
        stmts = build_probe_statements(t["table"], t["column"])
        for k in keys:
            cases.append({"table": t["table"], "column": t["column"],
                          "key": k, "statements": stmts})
    return cases, skipped


def _remove_copy(dst: Path) -> list[str]:
    """删除副本（含其 ``.wal``）；若自动创建的 ``_idxprobe`` 目录已空则一并删掉。

    :return: **残留路径列表**（空列表 = 全部删净）。

    🔴 为什么返回而不是静默吞（M19-D）：旧实现是 ``except OSError: pass``，
    删除失败（杀软占用 / 权限 / 残留句柄）时会**无声**留下一份整库副本
    （本库实测约 581.8 MB），而 ``copy_path`` 在 ``keep_copy=False`` 时恒为
    ``None`` ⇒ 调用方连「留了东西」都不知道，反复 ``--write-probe`` 会一块块累积。
    现在把失败路径原样带出，由调用方写进结果并打 warning，**失败必须可见**。
    """
    leftovers: list[str] = []
    for p in (dst, Path(str(dst) + ".wal")):
        try:
            if p.exists():
                p.unlink()
        except OSError as exc:
            leftovers.append(f"{p} ({type(exc).__name__}: {exc})")
    try:
        if dst.parent.name == "_idxprobe" and dst.parent.is_dir() and not any(dst.parent.iterdir()):
            dst.parent.rmdir()
    except OSError as exc:
        leftovers.append(f"{dst.parent} ({type(exc).__name__}: {exc})")
    return leftovers


def probe_index_write_path(db_path, *, targets=None, sample_size: int = 5,
                           workdir=None, keep_copy: bool = False,
                           copy_name: str = _DEFAULT_COPY_NAME,
                           timeout_per_case: int = 300) -> dict:
    """索引写侧探针主入口：在**副本**上逐 key 跑幂等 UPDATE，看 ``COMMIT`` 是否 FATAL。

    流程（关键：**绝不对源库做任何写操作**）
        1. :func:`resolve_copy_path` 解析副本路径（副本 == 源库 → ``ValueError``）；
        2. 校验源库存在 / 非空，并检查目标盘剩余空间；
        3. 复制 ``<db>``（若存在 ``<db>.wal`` 一并复制）到副本路径；
        4. 打开**副本**执行 ``CHECKPOINT``（折 WAL，使副本自洽；无 WAL 时为 no-op），
           并在同一连接上枚举 targets、采样 key；
        5. 逐用例起**独立子进程**（见 :func:`run_case_in_subprocess`）；
        6. ``finally`` 清理副本（``keep_copy=True`` 则保留）—— **只删自己创建的那份**
           （``created`` 标志，见下）。

    🔴 纵深防御：``finally`` 只在 ``shutil.copy2`` **成功之后**（``created = True``）
    才删副本。即便 :func:`resolve_copy_path` 的护栏被某种未知写法绕过，最坏结果也只是
    留下一份垃圾副本，**绝不会删掉源库**（M13-B2 修复的正是这个后果）。

    :param db_path: 源库路径（**只读**）。
    :param targets: ``list[dict]``，每项 ``{"table","column","name"[,"kind"]}``；
        ``None``（默认）自行枚举次要索引（见 :func:`enumerate_targets`）。
    :param sample_size: 每目标按频次采样的 key 条数（默认 5）。
    :param workdir: 副本目录；``None`` → ``<源库目录>/_idxprobe``（与源库同盘）。
    :param keep_copy: ``True`` 则保留副本并在结果里给出 ``copy_path``；默认跑完即删。
    :param copy_name: 副本文件名（默认 ``idxprobe_copy.duckdb``）。
    :param timeout_per_case: 单用例超时（秒，默认 300）。
    :return::
            {
              "ok": bool | None,   # None = 探针没能跑（见 error）；False = 确认索引损坏
              "corrupt": [{"table","column","key","error"}],
              "clean":   [{"table","column","key","result":"COMMIT_OK"}],
              "skipped": [{"table","column","reason"}],
              "copy_path": str | None,     # keep_copy=True 时为副本路径，否则 None（已清理）
              "copy_leftover": list[str] | None,  # 清理失败时的残留路径（None = 无残留）
              "elapsed_s": float,
              "error": str | None,         # ok=None 时给出原因
            }

    :raises ValueError: 仅当**副本路径等于源库路径**（参数错误，必须响亮失败；
        其余一切失败都降级为 ``ok=None``，**不抛异常**）。
    """
    t0 = time.time()
    result = {"ok": None, "corrupt": [], "clean": [], "skipped": [],
              "copy_path": None, "copy_leftover": None,
              "elapsed_s": 0.0, "error": None}

    # 安全护栏：此处是**唯一**允许抛异常的路径（调用方参数把副本指到了源库上）。
    dst = resolve_copy_path(db_path, workdir, copy_name)
    # 🔴 纵深防御：只有「本函数亲手 copy2 出来」的副本才会在 finally 被删。
    created = False

    try:
        src = Path(db_path)
        if not src.exists() or not src.is_file():
            result["error"] = f"源库不存在或不是文件：{src}"
            return result
        src_size = src.stat().st_size
        if src_size <= 0:
            result["error"] = f"源库为空文件：{src}"
            return result

        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            free = shutil.disk_usage(str(dst.parent)).free
        except Exception as exc:  # noqa: BLE001 - 目录/磁盘不可用 → 降级
            result["error"] = f"无法准备副本目录 {dst.parent}：{exc}"
            return result
        need = src_size * _DISK_FACTOR + _DISK_SLACK
        if free < need:
            result["error"] = (
                f"磁盘空间不足：{dst.parent} 剩余 {free / 1048576:.1f} MB，"
                f"副本至少需要 {need / 1048576:.1f} MB")
            return result

        # 3) 复制源库（只读文件，绝不对源库执行任何 SQL）
        shutil.copy2(str(src), str(dst))
        created = True  # 🔴 此后 finally 才允许删 dst
        wal_src = Path(str(src) + ".wal")
        if wal_src.exists():
            shutil.copy2(str(wal_src), str(dst) + ".wal")

        # 4) 对**副本** CHECKPOINT + 枚举 + 采样（全部只碰副本）
        with _open_copy(dst) as conn:
            try:
                conn.execute("CHECKPOINT")
            except Exception:  # noqa: BLE001, S110 - 无 WAL 时可能是 no-op/受限，不影响后续
                pass
            if targets is None:
                tgt_list, skipped = enumerate_targets(conn)
            else:
                tgt_list, skipped = _resolve_requested_targets(conn, targets)
            cases, plan_skipped = _plan_cases(conn, tgt_list, sample_size)
            skipped.extend(plan_skipped)

        if not tgt_list:
            result["skipped"] = skipped
            result["error"] = "未枚举到任何可用目标（无次要索引 / 全部被跳过）"
            return result
        if not cases:
            result["skipped"] = skipped
            result["error"] = "没有任何用例可跑（目标表采样为空）"
            return result

        # 5) 逐用例独立子进程
        raw: list[dict] = []
        for c in cases:
            res = run_case_in_subprocess(dst, c["statements"], c["key"], timeout_per_case)
            if res == _MARK_OK or res.startswith(_MARK_FATAL):
                raw.append({"table": c["table"], "column": c["column"],
                            "key": c["key"], "result": res})
            else:
                skipped.append({"table": c["table"], "column": c["column"], "reason": res})

        verdict = classify_write_probe(raw)
        if not verdict["clean"] and not verdict["corrupt"]:
            result["skipped"] = skipped
            result["error"] = "所有用例都未能给出定论（超时 / 子进程异常）"
            return result

        result["ok"] = verdict["ok"]
        result["corrupt"] = verdict["corrupt"]
        result["clean"] = verdict["clean"]
        result["skipped"] = skipped
        result["error"] = None
        return result
    except Exception as exc:  # noqa: BLE001 - 任何意外都降级为 ok=None，不抛
        result["error"] = f"探针执行失败：{exc}"
        return result
    finally:
        result["elapsed_s"] = round(time.time() - t0, 3)
        if keep_copy:
            result["copy_path"] = str(dst) if created else None
        elif created:
            # 🔴 删除失败必须可见（旧实现静默吞 OSError ⇒ 无声泄漏整库副本）。
            #    注意：本库函数**不 print**——CLI 的 --json 模式要求 stdout 只有 JSON。
            #    这里只写进结果字典，由 _print_summary 负责人类可读输出。
            leftovers = _remove_copy(dst)
            if leftovers:
                result["copy_leftover"] = leftovers


class _copy_connection:
    """极简上下文管理器：打开**副本**的读写连接，退出时关闭。"""

    def __init__(self, path):
        self._path = path
        self._conn = None

    def __enter__(self):
        import duckdb
        self._conn = duckdb.connect(str(self._path))
        return self._conn

    def __exit__(self, *exc):
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001, S110 - 关闭失败不影响结果
                pass
        return False


def _open_copy(path):
    return _copy_connection(path)


# ─────────────────────────────── CLI ───────────────────────────────

def _default_db_path() -> Path:
    """默认库路径：``config.DB_PATH``（tools/ 不是包，按路径插入仓库根后 import）。"""
    root = Path(__file__).resolve().parent.parent
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    import config
    return Path(config.DB_PATH)


def _print_summary(r: dict) -> None:
    """人类可读摘要（``--json`` 时不调用，保证 stdout 只含 JSON）。"""
    print("=== DuckDB 索引写侧探针（UPDATE 写回 → 触发索引删除）===")
    print(f"  耗时        : {r.get('elapsed_s')}s")
    leftover = r.get("copy_leftover") or []
    if leftover:
        print(f"  库副本      : ⚠ 清理失败，残留 {len(leftover)} 项（约一个库大小，请手动删除）")
        for it in leftover:
            print(f"                - {it}")
    else:
        print(f"  库副本      : {r.get('copy_path') or '(已清理)'}")
    if r.get("error"):
        print(f"  ⚠ 探针未能给出定论：{r['error']}")
    print(f"  确认损坏    : {len(r.get('corrupt') or [])}")
    for c in (r.get("corrupt") or [])[:_MAX_LIST]:
        print(f"     {c['table']}.{c['column']} key={c['key']}: {c.get('error')}")
    print(f"  COMMIT_OK   : {len(r.get('clean') or [])}")
    print(f"  跳过        : {len(r.get('skipped') or [])}")
    for s in (r.get("skipped") or [])[:_MAX_LIST]:
        print(f"     {s.get('table')}.{s.get('column')}: {s.get('reason')}")
    if r.get("ok") is True:
        print("\n结论：✓ 未发现索引写侧损坏（所有用例 COMMIT_OK）→ 退出码 0。")
    elif r.get("ok") is False:
        print("\n结论：✗ 确认索引损坏（COMMIT 抛 FATAL）→ 退出码 1。")
        print("      建议重建该索引（DROP INDEX + CREATE INDEX）或整体压缩库文件。")
    else:
        print("\n结论：探针未能运行 → 退出码 2。")


def main(argv=None) -> int:
    """CLI 入口：返回 0（健康）/ 1（确认损坏）/ 2（探针无法运行）。"""
    ap = argparse.ArgumentParser(
        description="DuckDB 索引写侧探针：在库副本上跑幂等 UPDATE，检测读侧看不见的索引损坏")
    ap.add_argument("--db", default=None, help="待检库文件（默认 config.DB_PATH）")
    ap.add_argument("--sample", type=int, default=5,
                    help="每个目标按频次采样的 key 条数（默认 5）")
    ap.add_argument("--json", action="store_true",
                    help="以 JSON 输出（stdout 只含合法 JSON）")
    ap.add_argument("--keep-copy", action="store_true",
                    help="保留库副本（默认跑完即删）")
    ap.add_argument("--workdir", default=None,
                    help="副本目录（默认 <源库目录>/_idxprobe，与源库同盘）")
    args = ap.parse_args(argv)

    db_path = Path(args.db) if args.db else _default_db_path()

    try:
        result = probe_index_write_path(
            db_path, sample_size=args.sample, workdir=args.workdir,
            keep_copy=args.keep_copy)
    except ValueError as exc:
        # 安全护栏（副本==源库 / copy_name 非法）→ 降级为「探针未能运行」。
        result = {"ok": None, "corrupt": [], "clean": [], "skipped": [],
                  "copy_path": None, "copy_leftover": None,
                  "elapsed_s": 0.0, "error": str(exc)}

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        _print_summary(result)

    if result["ok"] is None:
        return 2
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
