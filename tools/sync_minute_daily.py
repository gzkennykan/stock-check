# -*- coding: utf-8 -*-
"""
分钟线每日增量同步：通达信 .lc1 → minute.duckdb → 刷新复权 → 可选清理 C 盘。

设计要点
--------
1. **幂等**：`INSERT OR REPLACE` + 主键 (symbol, market, period, ts)，重复导入同一天不会产生重复行。
2. **只增量**：默认只解析修改时间晚于上次同步时间的文件；`--full` 强制全量。
3. **复权自动刷新**：导完立刻重建 adj_latest / adj_daily 与视图 min_kline_qfq，
   保证新的交易日也有因子（除权当天若不刷新，复权比会停留在旧值 → 信号错）。
4. **C 盘清理默认关闭**：`--clean` 才删，且删前会打印体积。

用法
----
    python tools/sync_minute_daily.py                 # 增量导入 + 刷新复权
    python tools/sync_minute_daily.py --clean         # 顺带删除 C 盘 .lc1
    python tools/sync_minute_daily.py --full          # 全量重导
    python tools/sync_minute_daily.py --dry-run       # 只看会做什么

退出码
------
    0  正常结束（含 --dry-run）
    1  未找到通达信 vipdoc 目录
    2  minline 下没有任何 .lc1（多半是没先在客户端下载 1 分钟线）
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from data.tdx_min_reader import get_vipdoc_path, scan_minline, import_to_duckdb  # noqa: E402

DEFAULT_MIN_DB = ROOT / "data_cache" / "minute.duckdb"
DEFAULT_DAILY_DB = ROOT / "data_cache" / "stock_system.duckdb"
STATE_FILE = ROOT / "data_cache" / "_minute_sync_state.json"


def _load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _save_state(st: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")


def pick_files(files: list[dict], since: float | None, full: bool) -> list[dict]:
    if full or since is None:
        return files
    out = []
    for f in files:
        try:
            if os.path.getmtime(f["path"]) > since:
                out.append(f)
        except Exception:
            out.append(f)
    return out


def refresh_qfq(min_db: Path, daily_db: Path) -> None:
    """导入后重建复权因子表与视图（复用 build_minute_qfq 的逻辑）。"""
    from tools.build_minute_qfq import build
    build(daily_db, min_db, dry_run=False)


def clean_c(files: list[dict], dry_run: bool) -> tuple[int, int]:
    """删除已导入的 C 盘 .lc1，返回 (成功数, 失败数)。"""
    ok = fail = 0
    for f in files:
        p = str(f["path"])
        if not os.path.exists(p):
            continue
        if dry_run:
            ok += 1
            continue
        try:
            os.remove(p)
            ok += 1
        except Exception:
            fail += 1
    return ok, fail


def main() -> int:
    ap = argparse.ArgumentParser(description="分钟线每日增量同步")
    ap.add_argument("--db", default=str(DEFAULT_MIN_DB))
    ap.add_argument("--daily-db", default=str(DEFAULT_DAILY_DB))
    ap.add_argument("--periods", default="5,15")
    ap.add_argument("--vipdoc", default=None)
    ap.add_argument("--full", action="store_true", help="忽略时间戳，全量重导")
    ap.add_argument("--clean", action="store_true", help="导入后删除 C 盘 .lc1")
    ap.add_argument("--no-qfq", action="store_true", help="跳过复权刷新")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    vp = get_vipdoc_path(a.vipdoc)
    if vp is None:
        print("✗ 未找到通达信 vipdoc 目录")
        return 1

    files = scan_minline(vp)
    if not files:
        print("✗ minline 下没有 .lc1 —— 请先在【中信证券/通达信客户端】的"
              "「盘后数据下载」勾选【1分钟线数据】、把日期范围设为当天并下载，"
              "完成后再跑本脚本。")
        return 2

    st = _load_state()
    since = st.get("last_sync_ts")
    todo = pick_files(files, since, a.full)
    print(f"vipdoc={vp}")
    print(f"扫描到 {len(files)} 个 .lc1，待处理 {len(todo)} 个"
          f"（上次同步: {st.get('last_sync_time') or '无'}）")

    if a.dry_run:
        for f in todo[:5]:
            print("  将导入", f["market"], f["symbol"], f["path"].name)
        print(f"[dry-run] 共 {len(todo)} 个")
        return 0

    if not todo:
        print("无新增文件，跳过导入。")
    else:
        periods = tuple(int(x) for x in a.periods.split(","))
        t0 = time.time()
        res = import_to_duckdb(todo, a.db, periods=periods, verbose=False)
        print(f"导入完成：文件 {res['files']}，1分钟 {res['rows_1m']:,} 条，"
              f"用时 {time.time()-t0:.1f}s，错误 {len(res['errors'])}")
        for p in periods:
            print(f"  {p}分钟线 {res['rows'][p]:,} 条")
        for e in res["errors"][:5]:
            print("  ERR", e)

    if not a.no_qfq:
        print("\n刷新复权因子与视图...")
        refresh_qfq(Path(a.db), Path(a.daily_db))

    if a.clean:
        total = sum(f["size"] for f in files)
        print(f"\n清理 C 盘 .lc1：{len(files)} 个，{total/2**30:.2f} GB")
        ok, fail = clean_c(files, dry_run=False)
        print(f"  删除成功 {ok}，失败 {fail}")
        if fail:
            print("  ⚠ 有文件删除失败（多半是通达信仍占用），请退出客户端后手动清理。")
    else:
        print("\n（未加 --clean，C 盘 .lc1 保留）")

    _save_state({
        "last_sync_ts": time.time(),
        "last_sync_time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "files_seen": len(files),
        "files_imported": len(todo),
    })
    print("\n完成。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
