"""申万行业分类 PIT 回填工具 —— 把 ``ak.stock_industry_clf_hist_sw()`` 的**全历史**分类
写入 ``industry_class_pit`` 表，供 ``data.database.get_industry_stocks_asof`` 做 as-of 查询。

背景（为什么要这个工具）
------------------------
``data/batch_backtest.py::run_industry_backtest`` 用「**今天**的行业成分」回测历史区间：
数据链为 ``data/industry_db.py::get_industry_stocks_from_db`` →
``stock_info.industry LIKE '%name%'``，而 ``stock_info.industry`` 由
``data/screener.py::_build_industry_mapping`` 构建 —— 它在 ``screener.py:249`` 对
``ak.stock_industry_clf_hist_sw()``（返回 ``(12929, 4)``：``symbol / start_date /
industry_code / update_time``）做 ``groupby("symbol").last()`` → **丢弃时间维度**，
每只股票只剩最新一条分类。于是回测任意历史区间时用的都是**当前**成分 → **行业前视偏差**。

本工具**保留全部历史记录**（每个 ``start_date`` 一行），把每只股票的每一次分类变更都落库，
使下游能按 as-of 时点取「当时真实有效」的成分股。

🔴 与 ``_build_industry_mapping`` 的关键差异（刻意的）
------------------------------------------------------
* ``_build_industry_mapping``：``groupby("symbol").last()`` → 每股**仅 1 行**（取最新），
  时间维度被丢弃；**这正是本次修复要消除的对象**。
* 本工具：**逐行保留**，每股可能多行（每个 ``start_date`` 一行）。**不做** ``groupby.last()``。

行业名派生
----------
``industry_name = data.screener._map_sw_code_to_names(industry_code)[0]``（一级行业名），
与 ``stock_info.industry`` 的口径**完全一致**（``populate_stock_industry`` 也取 ``[0]``），
保证 PIT 分支与遗留分支对同一只股票给出同名的行业标签。

🔴 SSL 绕过
-----------
照抄 ``data/screener.py:226-243``：临时 patch ``requests.Session.send`` 注入
``verify=False``，否则调用 ``ak.stock_industry_clf_hist_sw()`` 会抛 ``SSLError``。

退出码
------
* ``0`` —— 成功（``--dry-run`` 报告完毕 / 真跑写完）。
* ``2`` —— 参数或环境错误：库不存在 / ``--db`` 不存在 / 取数失败 / 变换失败 / 库被独占写不进。
  🔴 取数失败**绝不**假装成功（没有数据可回填）；库被独占**绝不**静默跳过、
  **绝不**改用只读连接去写。

用法
----
    python tools/backfill_industry_pit.py --dry-run           # 只报告将写多少行 + 抽样 5 行
    python tools/backfill_industry_pit.py --db copy.duckdb    # 写到副本库（不碰生产库）
    python tools/backfill_industry_pit.py                     # 真跑（写生产库）
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# ─────────────────────────── 退出码 ───────────────────────────
EXIT_OK = 0
EXIT_ENV = 2       # 参数 / 环境 / 取数 / 写库错误

#: 上游 ``ak.stock_industry_clf_hist_sw()`` 的列（现网实测）。
_INPUT_COLS = ["symbol", "start_date", "industry_code", "update_time"]
#: ``industry_class_pit`` 落库列（显式列名，遵循本仓约定）。
_OUTPUT_COLS = ["symbol", "start_date", "industry_code", "industry_name", "update_time"]


# ─────────────────────────── 纯函数（可单测） ───────────────────────────

def build_pit_frame(raw: pd.DataFrame) -> pd.DataFrame:
    """把接口原始表变换为 ``industry_class_pit`` 的落库形状（**纯函数**，不碰库 / 不联网）。

    🔴 逐行保留全部历史记录：**不做** ``groupby("symbol").last()``，``start_date`` 一律不去。
    输出行数与输入行数**一一对应**（只新增派生列 ``industry_name``）。

    :param raw: ``ak.stock_industry_clf_hist_sw()`` 的原始 DataFrame。
    :return: 含 :data:`_OUTPUT_COLS` 的 DataFrame（缺列 / 空数据时返回空表）；
        缺必需列时抛 ``ValueError``（响亮失败，不静默补空列）。
    """
    if raw is None or len(raw) == 0:
        return pd.DataFrame(columns=_OUTPUT_COLS)
    missing = [c for c in _INPUT_COLS if c not in raw.columns]
    if missing:
        raise ValueError(
            f"上游数据缺少必需列 {missing}（实际列：{list(raw.columns)}）")

    # 延迟 import：仅在真正变换时才引入 screener（其 import 期会在包级建映射表）。
    from data.screener import _map_sw_code_to_names

    df = raw.copy()
    # _map_sw_code_to_names 恒返回非空列表（末位兜底 6 位代码），[0] 即一级行业名。
    df["industry_name"] = df["industry_code"].map(
        lambda c: _map_sw_code_to_names(str(c))[0])
    return df[_OUTPUT_COLS].reset_index(drop=True)


def summarize(df: pd.DataFrame) -> dict:
    """统计待写规模（**纯函数**）：行数 / 覆盖 symbol 数 / 不同 start_date 数 / PK 重复数。"""
    if df is None or len(df) == 0:
        return {"rows": 0, "symbols": 0, "start_dates": 0, "pk_duplicates": 0}
    pk_cols = ["symbol", "start_date"]
    uniq = df.drop_duplicates(subset=pk_cols).shape[0]
    return {
        "rows": int(len(df)),
        "symbols": int(df["symbol"].nunique()),
        "start_dates": int(df["start_date"].nunique()),
        "pk_duplicates": int(len(df) - uniq),
    }


# ─────────────────────────── 取数（可注入） ───────────────────────────

def default_fetch() -> pd.DataFrame:
    """调 akshare 申万历史分类接口（**只在真正跑批时才 import akshare**）。

    照抄 ``data/screener.py:226-243`` 的 ``verify=False`` patch 姿势绕过本机 SSL 校验。
    🔴 与 ``_build_industry_mapping`` 不同：此处**不吞异常** —— 取数失败必须让调用方
    以退出码 2 响亮失败（没有数据可回填，绝不假装成功）。
    """
    import requests
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    _original_send = requests.Session.send

    def _patched_send(self, request, **kwargs):
        kwargs["verify"] = False
        return _original_send(self, request, **kwargs)

    import akshare as ak
    try:
        requests.Session.send = _patched_send
        return ak.stock_industry_clf_hist_sw()
    finally:
        requests.Session.send = _original_send


# ─────────────────────────── 写库 ───────────────────────────

def apply_db_override(db_path: str | None) -> Path:
    """在**首次连接之前**把 ``data.database.DB_PATH`` 覆盖为 ``--db`` 指定的库。

    照抄 ``tools/backfill_kline_amount.py:403`` / ``tools/check_db_integrity.py``：
    ``get_connection()`` 引用模块全局 ``DB_PATH``，先改全局再连接即生效；容器式的
    ``insert_industry_class_pit`` 内部走 ``get_connection()``，故覆盖后即写到副本库。
    ``--db`` 指定的库不存在 → 抛 ``ValueError``（调用方转退出码 2）。
    """
    import data.database as dbmod
    if db_path:
        p = Path(db_path)
        if not p.exists():
            raise ValueError(f"--db 指定的数据库不存在: {p}")
        dbmod.DB_PATH = p
    return Path(dbmod.DB_PATH)


def write_pit(df: pd.DataFrame) -> int:
    """全量替换写入 ``industry_class_pit``（幂等）；返回写入行数。

    委托 ``data.database.insert_industry_class_pit``（DELETE 后 INSERT，重跑结果一致）。
    延迟 import：该函数由并发工单 ③-1 提供，避免导入期硬依赖。
    """
    from data.database import insert_industry_class_pit
    return insert_industry_class_pit(df)


# ─────────────────────────── 辅助 ───────────────────────────

def _reconfigure_stdout() -> None:
    """把 stdout/stderr 强制为 UTF-8（本机代码页非 UTF-8，中文否则乱码）。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def _is_lock_error(exc: Exception) -> bool:
    """判定异常是否为「数据库文件被独占」（Windows ``WinError 32`` / DuckDB ``IOException``）。"""
    msg = f"{type(exc).__name__}: {exc}".lower()
    return any(k in msg for k in (
        "winerror 32", "conflicting lock", "could not set lock",
        "ioexception", "cannot open file", "being used by another process",
    ))


def _parse_args(argv):
    ap = argparse.ArgumentParser(
        prog="backfill_industry_pit.py",
        description="把申万行业历史分类（全历史，逐 start_date 一行）回填到 industry_class_pit。",
    )
    ap.add_argument("--dry-run", action="store_true",
                    help="只取数 + 变换 + 报告将写多少行与抽样 5 行，不写库")
    ap.add_argument("--db", default="", help="目标库路径（默认生产库；可指向副本库）")
    return ap.parse_args(argv)


def main(argv=None) -> int:
    """CLI 入口：返回 ``0`` / ``2``。"""
    args = _parse_args(argv)
    _reconfigure_stdout()

    try:
        db_path = apply_db_override(args.db.strip() or None)
    except ValueError as e:
        print(f"[err] {e}", file=sys.stderr)
        return EXIT_ENV
    print(f"[db] 目标库: {db_path}{'  [DRY-RUN]' if args.dry_run else ''}")

    # ── 取数：失败即响亮退出（没有数据可回填，绝不假装成功）──
    try:
        raw = default_fetch()
    except Exception as e:  # noqa: BLE001 - 网络/SSL/接口变更等一律视为环境错误
        print(f"[err] 取数失败（ak.stock_industry_clf_hist_sw）："
              f"{type(e).__name__}: {e}", file=sys.stderr)
        return EXIT_ENV
    if raw is None or len(raw) == 0:
        print("[err] 取数返回空表（没有数据可回填）。", file=sys.stderr)
        return EXIT_ENV

    try:
        df = build_pit_frame(raw)
    except ValueError as e:
        print(f"[err] 数据变换失败：{e}", file=sys.stderr)
        return EXIT_ENV

    stats = summarize(df)
    print(f"[pit] 原始 {len(raw)} 行 → 待写 {stats['rows']} 行；"
          f"覆盖 {stats['symbols']} 只 symbol；{stats['start_dates']} 个不同 start_date；"
          f"PK(symbol,start_date) 重复 {stats['pk_duplicates']} 行")

    if args.dry_run:
        print("[dry-run] 抽样 5 行（不写库）：")
        print(df.head(5).to_string(index=False))
        print("[dry-run] 未写库。退出码 0。")
        return EXIT_OK

    # ── 真跑：全量替换写库 ──
    try:
        n = write_pit(df)
    except Exception as e:  # noqa: BLE001 - 写库失败一律响亮退出（绝不静默跳过）
        if _is_lock_error(e):
            print(f"[err] 目标库被独占（{type(e).__name__}: {e}）。"
                  f"请先关闭占用该库的进程（如正在运行的 Streamlit / 其它 python 句柄）后重试。",
                  file=sys.stderr)
        else:
            print(f"[err] 写入 industry_class_pit 失败：{type(e).__name__}: {e}",
                  file=sys.stderr)
        return EXIT_ENV

    print(f"[pit] 已写入 {n} 行到 industry_class_pit（全量替换，幂等）。退出码 0。")
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
