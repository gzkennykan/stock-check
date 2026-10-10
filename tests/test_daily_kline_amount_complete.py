"""活库守卫：``daily_kline`` 的 ``amount`` 列必须全部有值（成交额完整性）。

背景
----
``data/sync.py::_fetch_latest_from_akshare`` 旧版把 akshare 返回的 DataFrame 裁成
OHLCV 5 列，丢掉 ``amount``（成交额/元）→ 所有 ``source='akshare'`` 行 amount 恒 NULL
（2026-10-10 实测污染 20,717 行，占全表 NULL 的 100%）。根因已在 ``data/sync.py``
修复（``_KLINE_SOURCE_COLS``），历史行由 ``tools/backfill_kline_amount.py`` 回填。

⚠️ 本守卫在**回填完成前会变红**（生产库当前 20,717 行 NULL）—— 这是**预期的红灯**，
它守卫的是「回填后必须为 0」，不是「现在就为 0」。回填：
``python tools/backfill_kline_amount.py``（或先 ``--check`` 看还剩多少）。

🔴 库被应用独占时必须**精确识别锁异常后 skip**，**禁止** ``except Exception: skip``
（项目铁律 13）。只识别锁异常，其余异常照常抛出。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import config  # noqa: E402

# 锁冲突的**窄**判据（照抄 tests/test_record_daily_signals.py / tools/preflight_db.py）：
# 只有这些明确措辞才判「被独占」，其余一律照抛。
_LOCK_HINTS = ("could not set lock", "conflicting lock", "being used by another process",
               "winerror 32", "另一个程序正在使用此文件")


def _null_count() -> int:
    """数 ``amount IS NULL``；被独占则精确识别锁文案后 skip。

    🔴 这里必须用 ``read_only=False``（与 ``data.database.get_connection()`` **同配置**）：
    本仓 ``get_connection()`` 始终以 read_only=False 打开，若同一进程已建该连接，
    再用 ``read_only=True`` 打开同一文件会抛 ``ConnectionException: ... different
    configuration``（**不是**锁文案），从而把「库被本进程占用」误判成测试 ERROR。
    read_only=False 同配置可复用同一实例；仅当**别的进程**独占时才会抛锁异常 → skip。
    照抄 tests/test_record_daily_signals.py / test_benchmark_index.py 的探针写法。
    """
    import duckdb

    try:
        con = duckdb.connect(str(config.DB_PATH), read_only=False)
    except (duckdb.IOException, OSError) as exc:
        if any(h in str(exc).lower() for h in _LOCK_HINTS):
            pytest.skip(f"DuckDB 被其它进程独占（应用可能正在运行），跳过：{exc}")
        raise
    try:
        return int(con.execute(
            "SELECT count(*) FROM daily_kline WHERE amount IS NULL").fetchone()[0])
    finally:
        con.close()


def test_daily_kline_amount_complete():
    """``SELECT count(*) FROM daily_kline WHERE amount IS NULL`` 必须 == 0（回填后）。"""
    if not Path(config.DB_PATH).exists():
        pytest.skip(f"生产库不存在：{config.DB_PATH}")

    n = _null_count()

    assert n == 0, (
        f"daily_kline 仍有 {n} 行 amount IS NULL（应由 tools/backfill_kline_amount.py "
        f"用本地 TDX .day 回填；先跑 --check 看按日分布）。")
