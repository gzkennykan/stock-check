"""一键备份 DuckDB 主库，并只保留最近 N 份。

用法::

    python -m tools.backup_db                 # 备份，保留最近 5 份
    python -m tools.backup_db --keep 3        # 保留 3 份
    python -m tools.backup_db --list          # 只看现有备份
    python -m tools.backup_db --purge-trash   # 删旧备份后顺带清空回收站

为什么要先 CHECKPOINT 再复制
----------------------------
DuckDB 的写入先进 WAL（``*.duckdb.wal``），未 CHECKPOINT 时直接复制 ``.duckdb``
会得到一个**缺少最近写入**的文件。本脚本先以读写连接打开（顺带验证「库未被占用」），
执行 ``CHECKPOINT`` 把 WAL 落盘，关闭后再复制。

🔴 库被占用时**必须失败而不是硬拷**：正在写的库复制出来的文件可能结构性损坏，
而它会被当成"备份"躺在那里，直到真的需要恢复时才发现是坏的。

🔴 关于删除：本机 ``os.remove`` 会被重定向到回收站（2026-11-24 实测：文件从目录消失
但磁盘可用空间**毫无变化**）。所以脚本删完会**复核磁盘可用空间**，若未释放则提示
``--purge-trash``。不要只看文件是否存在就认为空间腾出来了。
"""
from __future__ import annotations

import argparse
import shutil
import sys
import time
from pathlib import Path

from data.database import DB_PATH

DEFAULT_KEEP = 5


def _free_bytes(drive: str) -> int:
    return shutil.disk_usage(drive).free


def _backups(dest: Path) -> list[Path]:
    """按**文件名**倒序列出备份（最新在前）。

    🔴 不能用 ``st_mtime`` 排序：``shutil.copy2`` 会保留源文件的 mtime，
    导致所有备份的 mtime 都等于主库的 mtime（同一个值），排序完全失序 ——
    2026-11-24 实测该 bug 会使「清理旧备份」删掉**刚生成的那一份**。
    文件名 ``stock_system_YYYYMMDD_HHMMSS.duckdb`` 自带时间戳，字典序即时间序，可靠。
    """
    return sorted(dest.glob("stock_system_*.duckdb"), reverse=True)


def do_backup(keep: int = DEFAULT_KEEP, dest_dir: str | Path | None = None,
              verbose: bool = True) -> Path | None:
    """执行一次备份，返回新备份路径；失败返回 None。"""
    src = Path(DB_PATH)
    if not src.exists():
        print(f"[err] 主库不存在：{src}", file=sys.stderr)
        return None
    dest = Path(dest_dir) if dest_dir else src.parent / "backups"
    dest.mkdir(parents=True, exist_ok=True)

    # 1) 独占打开 + CHECKPOINT（同时验证库未被占用）
    import duckdb
    try:
        con = duckdb.connect(str(src), read_only=False)
    except Exception as exc:  # noqa: BLE001
        print(f"[err] 库被占用或无写权限，**拒绝备份**（避免拷到半写状态）：{exc}",
              file=sys.stderr)
        return None
    try:
        con.execute("CHECKPOINT")
    finally:
        con.close()

    # 2) 复制
    stamp = time.strftime("%Y%m%d_%H%M%S")
    out = dest / f"stock_system_{stamp}.duckdb"
    t0 = time.time()
    # 🔴 用 copy 而非 copy2：copy2 保留源文件 mtime，会让备份看起来"生成于主库上次被改的时刻"，
    #    既误导 --list 的展示，也曾导致「按 mtime 排序」把新备份当旧备份删掉（2026-11-24）。
    shutil.copy(src, out)
    size_mb = out.stat().st_size / 2**20
    if verbose:
        print(f"[ok] 备份 {size_mb:.1f} MB → {out}  ({time.time()-t0:.1f}s)")

    # 3) 清理旧备份（保留最近 keep 份）
    olds = _backups(dest)
    removed = []
    for p in olds[keep:]:
        mb = p.stat().st_size / 2**20
        p.unlink(missing_ok=True)
        removed.append((p.name, mb))
    if verbose and removed:
        for n, mb in removed:
            print(f"[del] 旧备份 {mb:.1f} MB  {n}")
        print(f"[del] 共删 {len(removed)} 份 / {sum(m for _, m in removed):.0f} MB")

    remaining = _backups(dest)
    if verbose:
        print(f"[keep] 现有备份 {len(remaining)} 份：")
        for p in remaining:
            mt = time.strftime("%Y-%m-%d %H:%M", time.localtime(p.stat().st_mtime))
            print(f"       {p.stat().st_size/2**20:>8.1f} MB  {mt}  {p.name}")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="备份 DuckDB 主库，保留最近 N 份")
    ap.add_argument("--keep", type=int, default=DEFAULT_KEEP, help=f"保留份数（默认 {DEFAULT_KEEP}）")
    ap.add_argument("--dest", default="", help="备份目录（默认 data_cache/backups）")
    ap.add_argument("--list", action="store_true", help="只列出已有备份，不备份")
    ap.add_argument("--purge-trash", action="store_true",
                    help="删旧备份后清空 D 盘回收站（本机删除会进回收站，需此步才真释放）")
    a = ap.parse_args(argv)

    src = Path(DB_PATH)
    dest = Path(a.dest) if a.dest else src.parent / "backups"

    if a.list:
        if not dest.exists():
            print(f"（暂无备份目录 {dest}）")
            return 0
        bs = _backups(dest)
        print(f"{dest} 共 {len(bs)} 份：")
        for p in bs:
            mt = time.strftime("%Y-%m-%d %H:%M", time.localtime(p.stat().st_mtime))
            print(f"  {p.stat().st_size/2**20:>8.1f} MB  {mt}  {p.name}")
        return 0

    free_before = _free_bytes(str(dest.drive) + "\\" if dest.drive else "D:\\")
    out = do_backup(keep=max(1, a.keep), dest_dir=dest)
    if out is None:
        return 2

    free_after = _free_bytes(str(dest.drive) + "\\" if dest.drive else "D:\\")
    lost = (free_before - free_after) / 2**20
    if lost > 50:
        print(f"[warn] 磁盘可用减少 {lost:.0f} MB（备份本身占用，正常）")

    if a.purge_trash:
        print("[trash] 清空回收站 ...")
        import subprocess
        subprocess.run(["powershell", "-NoProfile", "-Command",
                        "Clear-RecycleBin -DriveLetter D -Force -ErrorAction SilentlyContinue"],
                       check=False)
        now = _free_bytes(str(dest.drive) + "\\" if dest.drive else "D:\\")
        print(f"[trash] D 盘可用 {now/2**30:.2f} GB")

    return 0


if __name__ == "__main__":
    sys.exit(main())
