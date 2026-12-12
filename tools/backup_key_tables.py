"""备份**不可重建**的关键表（Parquet 快照，体积极小）。

为什么只备份这三张
------------------
库里 27 张表，占 672 MB 的 99% 是 `daily_kline` / `fund_flow_daily_tx` 这类
**可以从 TDX / 腾讯 / akshare 重新拉取**的数据，每天全库备份 672 MB 换来的
安全感很低（保留 5 份 = 固定 3.36 GB，且净增为 0，但仍是浪费）。

真正**丢了不可再生**的只有：
* ``signal_records`` —— 每日候选清单的历史（`daily_picks --record` 累积），
  它支撑「上一批表现」的 review 连续性，丢了会让度量回退到更早批次；
* ``trade_ledger``    —— 真实交易台账（人工录入，无法重算）；
* ``watchlist``       —— 自选股（人工维护）。

这三张合计约 9 千行，导出后只有 **几百 KB**，每天跑成本可忽略。

用法::

    python -m tools.backup_key_tables            # 导出，保留最近 30 天
    python -m tools.backup_key_tables --keep 7
    python -m tools.backup_key_tables --list
"""
from __future__ import annotations

import argparse
import shutil
import sys
import time
from pathlib import Path

import duckdb

from data.database import DB_PATH

#: 只备份这三张（加表前先确认它确实不可重建）。
KEY_TABLES: tuple[str, ...] = ("signal_records", "trade_ledger", "watchlist")

DEFAULT_KEEP = 30


def _snapshot_dirs(root: Path) -> list[Path]:
    """按目录名（YYYYMMDD）倒序，最新在前。"""
    if not root.exists():
        return []
    return sorted([p for p in root.iterdir() if p.is_dir()], reverse=True)


def backup(keep: int = DEFAULT_KEEP, dest_root: str | Path | None = None,
           verbose: bool = True) -> Path | None:
    """导出关键表到一个带日期戳的目录，返回该目录；失败返回 None。"""
    db = Path(DB_PATH)
    if not db.exists():
        print(f"[err] 主库不存在：{db}", file=sys.stderr)
        return None
    root = Path(dest_root) if dest_root else db.parent / "backups" / "key_tables"
    stamp = time.strftime("%Y%m%d")
    out = root / stamp
    out.mkdir(parents=True, exist_ok=True)

    # 只读连接：备份不该干扰任何写入方
    con = duckdb.connect(str(db), read_only=True)
    total_rows = 0
    manifest: list[str] = []
    t0 = time.time()
    try:
        for tbl in KEY_TABLES:
            try:
                n = con.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0]
            except Exception as exc:  # noqa: BLE001
                print(f"[warn] {tbl} 读取失败，跳过：{exc}", file=sys.stderr)
                continue
            target = out / f"{tbl}.parquet"
            con.execute(f'COPY (SELECT * FROM "{tbl}") TO ? (FORMAT PARQUET)', [str(target)])
            size_kb = target.stat().st_size / 1024
            total_rows += n
            manifest.append(f"{tbl}\t{n} 行\t{size_kb:.1f} KB")
            if verbose:
                print(f"  [{tbl:<15}] {n:>7,} 行 → {size_kb:>8.1f} KB")
    finally:
        con.close()

    if not manifest:
        print("[err] 没有任何表被导出", file=sys.stderr)
        return None

    (out / "MANIFEST.txt").write_text(
        f"备份时间: {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"源库: {db}\n\n" + "\n".join(manifest) + f"\n\n合计 {total_rows:,} 行\n",
        encoding="utf-8")

    if verbose:
        dir_mb = sum(f.stat().st_size for f in out.iterdir()) / 2**20
        print(f"[ok] {out}  合计 {total_rows:,} 行 / {dir_mb:.2f} MB  "
              f"({time.time()-t0:.1f}s)")

    # 清理旧快照
    olds = _snapshot_dirs(root)
    removed = 0
    for p in olds[keep:]:
        shutil.rmtree(p, ignore_errors=True)
        removed += 1
    if verbose and removed:
        print(f"[del] 清理 {removed} 个旧快照（保留最近 {keep} 份）")

    remaining = _snapshot_dirs(root)
    if verbose:
        print(f"[keep] 现有快照 {len(remaining)} 份")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="备份不可重建的关键表（Parquet）")
    ap.add_argument("--keep", type=int, default=DEFAULT_KEEP, help=f"保留天数（默认 {DEFAULT_KEEP}）")
    ap.add_argument("--dest", default="", help="备份根目录（默认 data_cache/backups/key_tables）")
    ap.add_argument("--list", action="store_true", help="只列出已有快照")
    a = ap.parse_args(argv)

    db = Path(DB_PATH)
    root = Path(a.dest) if a.dest else db.parent / "backups" / "key_tables"

    if a.list:
        dirs = _snapshot_dirs(root)
        if not dirs:
            print(f"（暂无快照 {root}）")
            return 0
        print(f"{root} 共 {len(dirs)} 份：")
        for p in dirs:
            mb = sum(f.stat().st_size for f in p.iterdir()) / 2**20
            print(f"  {p.name}  {mb:.2f} MB  ({len(list(p.glob('*.parquet')))} 张表)")
        return 0

    return 0 if backup(keep=max(1, a.keep), dest_root=root) else 2


if __name__ == "__main__":
    sys.exit(main())
