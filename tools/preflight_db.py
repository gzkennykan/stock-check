"""每日同步前置自检 —— 在跑整条链路前，先确认 DuckDB 能被**写打开**（只探测，不写库）。

为什么需要这一步（问题背景）
--------------------------
1. ``data/database.py`` 的 ``get_connection()`` 是**进程级单例**，其 ``close()`` 是 no-op，
   且**即使调用方传 ``read_only=True``，它也会 ``duckdb.connect(path, read_only=False)``**。
   于是只要 Streamlit 应用一开着，从启动到关闭的**全过程**都独占
   ``data_cache/stock_system.duckdb``（DuckDB 单写者模型：同一文件同时只允许
   一个读写连接）。
2. 每日 18:00 由 Windows 计划任务 ``StockSystemDailySync`` 触发 ``sync_daily.bat``。
   用户很可能此刻正开着应用 → 应用独占库 → 同步链路第一步即锁冲突。
3. ``sync_daily.bat`` 每步后 ``if errorlevel 1 goto :SYNC_FAIL``（fail-fast）。
   一旦第一步锁冲突，后续步骤（含 ``record_daily_signals`` / ``gen_daily_orders``）
   全部不跑，**当天数据静默丢失**，且用户拿不到任何明确提示。

本工具把「应用开着 → 整条链路静默失败」变成「**早失败 + 明确提示 + 可自愈**」：
  * 在链路最前面探测库是否可用；
  * 被独占时**有界等待**（轮询重试），给出占用者信息与中文提示，等用户关掉应用后自愈；
  * 等待超时或库文件缺失/损坏时，以**非零退出码**让 ``sync_daily.bat`` 的 fail-fast 生效，
    避免后续步骤在坏状态下继续。

为什么不能用「只 stat 文件」判断
------------------------------
「文件存在 / 大小正常」**无法**反映锁状态：被独占的库文件依旧存在、大小不变，
但它此刻**不可写打开**。真锁状态只能靠**真连接试打开**才能拿到。因此本工具铁律：
用 ``duckdb.connect(db, read_only=False)`` 实测（失败即成功识别锁冲突，成功即立刻 close）。

⚠️ 绝不写库：
  * 先做 ``Path.exists()`` 守卫——因为 ``duckdb.connect(path, read_only=False)`` 对
    **不存在的路径**会**创建**一个新库文件（那就是一次磁盘写入）。文件不存在 → 直接 fatal。
  * 连接成功后**立刻 ``close()``**，不执行任何 DDL/DML，不做任何写操作。
  * 探测成功即返回，绝不改动 ``data_cache/stock_system.duckdb`` 的内容。

退出码
------
* ``0`` —— 数据库可写打开（正常）。
* ``5`` —— 被其它进程独占（locked），且等待超时 / ``--wait-seconds 0`` 不等待。
* ``6`` —— 致命（fatal）：库文件不存在 / 损坏 / 权限拒绝等，等待无意义。

用法
----
    python tools/preflight_db.py                      # 默认库，最长等 1800s，轮询 60s
    python tools/preflight_db.py --wait-seconds 0     # 不等待，立刻判定（CI / 快速探测）
    python tools/preflight_db.py --db path.duckdb     # 探测指定库
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# ─────────────────────────── 退出码 ───────────────────────────
EXIT_OK = 0        # 可写打开成功
EXIT_LOCKED = 5    # 被独占且等待超时 / 不等待
EXIT_FATAL = 6     # 致命（缺失 / 损坏 / 权限），等待无意义

# ─────────────────────────── 分类常量 ───────────────────────────
KIND_LOCKED = "locked"
KIND_FATAL = "fatal"

# 锁冲突的**窄**判据：只有这些明确措辞才归 ``locked``，其余一律 ``fatal``。
# （判据必须窄：把「库损坏」误判为「锁」会让真故障被静默等待 30 分钟。）
_LOCK_HINTS: tuple[str, ...] = (
    "另一个程序正在使用此文件",       # Windows 中文系统文件锁文案
    "file is already open",           # DuckDB：File is already open in <exe> (PID x)
    "being used by another process",  # Python WinError 32 文案
    "could not set lock",             # DuckDB 文件锁失败文案
)

#: 从异常文本里抠「占用者」用：``PID 8852`` 与解释器路径 ``...\\python.exe``。
_PID_RE = re.compile(r"PID\s+(\d+)", re.IGNORECASE)
_EXE_RE = re.compile(r"[A-Za-z]:\\[^\s\"()]+\.exe", re.IGNORECASE)


# ─────────────────────────── 纯函数（可单测的判定核心） ───────────────────────────

def classify_open_error(exc: BaseException) -> str:
    """把「打开库失败」的异常分类为 ``"locked"`` 或 ``"fatal"``。

    🔴 判据要**窄**：只有当异常文本明确是**文件被另一进程占用**时才返回 ``"locked"``；
    其余一切（库损坏、权限拒绝、IO 错误、无关异常……）一律 ``"fatal"``。
    否则一个真·库损坏会被误判成锁冲突，被静默等待 ``--wait-seconds`` 后仍然失败，
    白白浪费时间且掩盖真故障。

    :param exc: 打开数据库时抛出的异常。
    :return: ``KIND_LOCKED``（被独占，可重试）或 ``KIND_FATAL``（致命，不重试）。
    """
    text = str(exc).lower()
    if any(hint in text for hint in _LOCK_HINTS):
        return KIND_LOCKED
    return KIND_FATAL


def extract_holder(exc_text: str) -> str | None:
    """从异常文本里提取「占用者」描述（``PID 8852`` 与解释器路径）。

    :param exc_text: 异常文本（通常是 ``str(exc)``）。
    :return: 形如 ``"PID 8852（C:\\...\\python.exe）"`` 的描述；提取不到 PID 时返回 ``None``
        （**不编造**占用者）。
    """
    pid_match = _PID_RE.search(exc_text)
    if not pid_match:
        return None
    pid = pid_match.group(1)
    exe_match = _EXE_RE.search(exc_text)
    if exe_match:
        return f"PID {pid}（{exe_match.group(0)}）"
    return f"PID {pid}"


def should_retry(elapsed_seconds: float, wait_seconds: float, poll_seconds: float) -> bool:
    """判定是否还应继续重试（未超上限 → ``True``）。

    语义（严格）：
      * ``wait_seconds <= 0`` → 恒 ``False``（不等待，立刻判定）；
      * ``elapsed_seconds < wait_seconds`` → ``True``；
      * ``elapsed_seconds >= wait_seconds`` → ``False``（已达/超过上限）。

    :param elapsed_seconds: 自首次探测起的累计已等待秒数。
    :param wait_seconds: 允许等待的上限秒数；``0`` 表示不等待。
    :param poll_seconds: 轮询间隔秒数（保留以对齐调用方接口，本判定不直接使用它）。
    :return: 是否继续重试。
    """
    del poll_seconds  # 间隔只影响 sleep 时长，不影响「是否还可重试」的判定
    if wait_seconds <= 0:
        return False
    return elapsed_seconds < wait_seconds


# ─────────────────────────── IO（与判定分离） ───────────────────────────

def try_open_writable(db_path) -> tuple[bool, BaseException | None]:
    """**真连接**试打开库（可写），立刻 close；只探测，不写库。

    :param db_path: DuckDB 文件路径（调用方应已确保其存在）。
    :return: ``(True, None)`` 打开成功；``(False, exc)`` 打开失败并原样带出异常，
        交由 :func:`classify_open_error` 判定。
    """
    import duckdb

    try:
        con = duckdb.connect(str(db_path), read_only=False)
    except BaseException as exc:  # noqa: BLE001 - 需把真实锁异常原样带出交由 classify
        return False, exc
    try:
        con.close()  # 立刻关闭：只拿「真实锁状态」，不执行任何写操作
    except BaseException:  # noqa: BLE001 - 探测性关闭失败不影响本次判定结果
        return True, None  # 打开成功即为可写；关闭失败（偶发）仍判定为 OK
    return True, None


# ─────────────────────────── 辅助 ───────────────────────────

def _default_db() -> Path:
    """默认库路径（延迟导入 config，避免无库环境在 import 期产生副作用）。"""
    try:
        import config
        return Path(config.DB_PATH)
    except Exception:  # noqa: BLE001 - 极端环境退化到约定路径
        return _ROOT / "data_cache" / "stock_system.duckdb"


def _reconfigure_stdout() -> None:
    """把 stdout/stderr 强制为 UTF-8（本机代码页非 UTF-8，中文否则会乱码/报错）。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):  # 非文本流 / 已重定向
            pass


def _parse_args(argv):
    """解析命令行参数。"""
    ap = argparse.ArgumentParser(
        prog="preflight_db.py",
        description="每日同步前置自检：探测 DuckDB 是否可写打开（只探测、不写库）。",
    )
    ap.add_argument("--db", default="",
                    help="目标库路径（默认使用生产库 config.DB_PATH）")
    ap.add_argument("--wait-seconds", type=int, default=1800,
                    help="被独占时最长等待秒数（0=不等待，立刻判定；默认 1800）")
    ap.add_argument("--poll-seconds", type=int, default=60,
                    help="重试轮询间隔秒数（默认 60）")
    return ap.parse_args(argv)


# ─────────────────────────── 编排 ───────────────────────────

def main(argv=None) -> int:
    """CLI 入口：编排探测与有界等待，返回退出码 ``0`` / ``5`` / ``6``。

    :param argv: 命令行参数列表；``None`` 时取 ``sys.argv[1:]``。
    :return: ``EXIT_OK`` / ``EXIT_LOCKED`` / ``EXIT_FATAL``。
    """
    args = _parse_args(argv)
    _reconfigure_stdout()

    db_path = Path(args.db) if args.db else _default_db()
    wait_seconds = max(0, int(args.wait_seconds))
    poll_seconds = max(1, int(args.poll_seconds))

    print(f"[preflight] 目标库: {db_path}")

    # 铁律 1：先做存在性守卫。duckdb.connect(read_only=False) 对不存在的路径会**创建**库文件，
    # 那是一次磁盘写入——必须在此拦下，绝不因「探测」而新建/污染库。
    if not db_path.exists():
        print(f"[preflight] FATAL: 数据库文件不存在：{db_path}")
        print("[preflight] 库文件缺失，等待无意义。请先确认数据目录是否被移动/删除。")
        return EXIT_FATAL

    start = time.monotonic()
    announced_lock = False

    while True:
        ok, exc = try_open_writable(db_path)
        if ok:
            print("[preflight] OK: 数据库可写打开")
            return EXIT_OK

        kind = classify_open_error(exc) if exc is not None else KIND_FATAL
        if kind == KIND_FATAL:
            print(f"[preflight] FATAL: 数据库无法打开（非锁原因）：{exc}")
            print("[preflight] 属致命错误（缺失/损坏/权限），等待无意义。")
            return EXIT_FATAL

        # ── 被独占（locked） ──
        holder = extract_holder(str(exc))
        elapsed = time.monotonic() - start

        if not announced_lock:
            print("[preflight] 检测到数据库被其它进程独占（locked）。")
            print(f"[preflight]   占用者   : {holder if holder else '未知（异常文本未含 PID）'}")
            print(f"[preflight]   原始错误 : {exc}")
            print("[preflight]   原因     : Streamlit 应用常驻时会独占 "
                  "data_cache/stock_system.duckdb（DuckDB 单写者）。")
            announced_lock = True

        if not should_retry(elapsed, wait_seconds, poll_seconds):
            print("[preflight] FATAL: 等待超时，数据库仍被独占。"
                  "请关闭 Streamlit 应用后手动重跑 sync_daily.bat。")
            return EXIT_LOCKED

        holder_txt = holder if holder else "另一个进程"
        # 严格不超上限：最后一轮只 sleep 剩余时间。
        remaining = wait_seconds - elapsed
        sleep_for = min(float(poll_seconds), remaining)
        print(f"[preflight] 等待中 (已等 {int(elapsed)}s / 上限 {wait_seconds}s)："
              f"库被 {holder_txt} 独占。请关闭 Streamlit 应用窗口。")
        time.sleep(max(0.0, sleep_for))


if __name__ == "__main__":
    raise SystemExit(main())
