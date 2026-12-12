"""腾讯自选股资金流回补：MCP 落盘 JSON → ``fund_flow_daily_tx``。

为什么要这个工具（2026-11-21）
------------------------------------------------
腾讯源只能通过 WorkBuddy 的 MCP 工具 ``data_fund_flow`` 取数：其后端
(``stockbuddy.qq.com``) 要 OAuth，本地凭据文件里的 ``accessToken`` 是**加密引用**
（实测长度 3 字符、拿去请求返回 ``invalid_token``），且腾讯没有公开的资金流历史
HTTP 端点（``ifzq`` 各 controller 变体一律 ``Can't load controller``、
``proxy.finance`` 全 404）。因此**无法**像东财那样由脚本直接抓数。

可行流程：由调用方逐批发起 MCP 调用（单批约 50 只 × 120 日），MCP 的超大返回会
自动落盘为 ``tool-results/mcp-westock-mcp-data_fund_flow-*.txt``；本工具把这些
落盘文件解析、清洗、补齐价格后统一写库。

口径（🔴 三条都不许改）
------------------------------------------------
1. **净额单位已是「元」**，直接落库、不得再乘 10000。
   实测：``data_fund_flow`` 的 ``MainNetFlow=-129711286.43`` 与
   ``tool_ranking`` 的 ``MainNetIn=-12971.13``（万元）完全对应。
2. **close / pct_change 不从腾讯取**，改用 ``daily_kline`` 的**前复权价**派生。
   腾讯 ``ClosePrice`` 是不复权原始价，直接用会与全库前复权口径冲突。
3. 三张资金流表（同花顺 ``fund_flow_daily`` / 东财 ``_em`` / 腾讯 ``_tx``）
   **严禁 join / union**：三家对「主力」与分档的定义不同。

退出码
------------------------------------------------
* ``0`` —— 写入成功（或本次无新文件，属正常）
* ``2`` —— 环境错误（库不可写 / 参数非法）
* ``4`` —— 部分解析失败，但已写的行有效
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

EXIT_OK = 0
EXIT_ENV = 2
EXIT_PARTIAL = 4

#: 腾讯字段 → 落库列。注意全部**已是元**，不做缩放。
_FIELD_MAP = {
    "MainNetFlow": "main_net",     # 主力净流入
    "JumboNetFlow": "xl_net",      # 超大单
    "BlockNetFlow": "l_net",       # 大单
    "MidNetFlow": "m_net",         # 中单
    "SmallNetFlow": "s_net",       # 小单
}

_TX_COLS = ["symbol", "trade_date", "close", "pct_change",
            "main_net", "xl_net", "l_net", "m_net", "s_net"]

#: 默认扫描 MCP 落盘目录（WorkBuddy 把超大返回存这里）
_DEFAULT_GLOB = str(Path.home() / ".workbuddy" / "projects" / "*"
                    / "*" / "tool-results"
                    / "mcp-westock-mcp-data_fund_flow-*.txt")


def _to_float(v) -> float | None:
    """字符串/数字 → float，空值与非数值 → None。"""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if not s or s in ("-", "--", "None", "null"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _short_symbol(code: str) -> str | None:
    """``sz000001`` / ``600519.SH`` → 6 位 ``000001``。"""
    if not code:
        return None
    s = str(code).strip().lower()
    if "." in s:                      # 600519.sh
        s = s.split(".")[0]
    if s[:2] in ("sh", "sz", "bj"):
        s = s[2:]
    s = s.zfill(6)
    return s if (len(s) == 6 and s.isdigit()) else None


def parse_payload(obj) -> list[dict]:
    """把一个 MCP 返回体解析成规整行（**纯函数**）。

    兼容两种结构：
    * 单码：``{"data": {"code": "sz000001", "data": [ {...}, ... ]}}``
    * 多码：``{"data": {"sz000001": {"code": ..., "data": [...]}, ...}}``
    """
    if not isinstance(obj, dict):
        return []
    data = obj.get("data")
    blocks: list[dict] = []
    if isinstance(data, dict):
        if isinstance(data.get("data"), list):
            blocks = [data]                       # 单码
        else:
            blocks = [v for v in data.values()
                      if isinstance(v, dict) and isinstance(v.get("data"), list)]
    elif isinstance(data, list):
        blocks = [v for v in data if isinstance(v, dict)
                  and isinstance(v.get("data"), list)]

    rows: list[dict] = []
    for blk in blocks:
        for r in blk.get("data") or []:
            if not isinstance(r, dict):
                continue
            sym = _short_symbol(r.get("code") or r.get("SecuCode") or blk.get("code"))
            d = r.get("date") or r.get("EndDate")
            if not sym or not d:
                continue
            rec = {"symbol": sym, "trade_date": str(d)[:10]}
            for src, dst in _FIELD_MAP.items():
                rec[dst] = _to_float(r.get(src))
            rows.append(rec)
    return rows


def load_files(pattern: str) -> tuple[pd.DataFrame, int, list[str]]:
    """读取全部落盘文件 → 去重后的 DataFrame；返回 (df, 文件数, 坏文件列表)。"""
    import glob as _glob

    files = [Path(p) for p in sorted(_glob.glob(pattern))]

    rows: list[dict] = []
    bad: list[str] = []
    for f in files:
        try:
            obj = json.loads(f.read_text(encoding="utf-8", errors="replace"))
        except Exception as exc:  # noqa: BLE001 - 坏文件不应中断整体
            bad.append(f"{f.name}: {type(exc).__name__}")
            continue
        rows.extend(parse_payload(obj))

    if not rows:
        return pd.DataFrame(columns=_TX_COLS), len(files), bad

    df = pd.DataFrame(rows)
    df["trade_date"] = pd.to_datetime(df["trade_date"], errors="coerce").dt.date
    df = df.dropna(subset=["trade_date"])
    df = df.drop_duplicates(subset=["symbol", "trade_date"], keep="last")
    return df.reset_index(drop=True), len(files), bad


def attach_price(con, df: pd.DataFrame, pad_days: int = 15) -> pd.DataFrame:
    """从 ``daily_kline`` 补前复权 ``close`` 与 ``pct_change``。

    ``pad_days`` 往前多取若干天，保证区间首日也能算出涨跌幅（否则首日会是 NaN）。
    """
    if df.empty:
        return df
    d0 = min(df["trade_date"])
    d1 = max(df["trade_date"])
    k = con.execute(
        """
        SELECT symbol, trade_date, close
        FROM daily_kline
        WHERE trade_date BETWEEN (?::DATE - ?::INTEGER) AND ?::DATE
        ORDER BY symbol, trade_date
        """, [d0, pad_days, d1]).df()
    if k.empty:
        df["close"] = None
        df["pct_change"] = None
        return df

    k["trade_date"] = pd.to_datetime(k["trade_date"]).dt.date
    k = k.sort_values(["symbol", "trade_date"])
    k["pct_change"] = k.groupby("symbol", observed=True)["close"].pct_change() * 100.0
    k = k[["symbol", "trade_date", "close", "pct_change"]]

    out = df.merge(k, on=["symbol", "trade_date"], how="left")
    return out


def write_rows(con, df: pd.DataFrame) -> int:
    """显式列名 ``INSERT OR REPLACE``（重复跑幂等）。"""
    if df.empty:
        return 0
    w = df[_TX_COLS].copy()
    con.execute("BEGIN")
    try:
        con.execute(f"""
            INSERT OR REPLACE INTO fund_flow_daily_tx
                ({", ".join(_TX_COLS)})
            SELECT {", ".join(_TX_COLS)} FROM w
        """)
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return len(w)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="backfill_fund_flow_tx.py",
        description="腾讯资金流：解析 MCP 落盘 JSON → fund_flow_daily_tx")
    ap.add_argument("--glob", default=_DEFAULT_GLOB,
                    help="MCP 落盘文件的 glob 模式")
    ap.add_argument("--db", default="", help="目标库路径（默认生产库）")
    ap.add_argument("--dry-run", action="store_true", help="只解析不写库")
    ap.add_argument("--no-mf", action="store_true",
                    help="写完不重建 mf_strength_daily（默认会自动重建）")
    args = ap.parse_args(argv)

    df, n_files, bad = load_files(args.glob)
    print(f"[tx] 扫描文件 {n_files} 个，解析出 {len(df)} 行（去重后）")
    for b in bad[:10]:
        print(f"  [warn] 坏文件 {b}")
    if df.empty:
        print("[tx] 无数据可写（MCP 落盘目录为空？）")
        return EXIT_OK if n_files == 0 else EXIT_PARTIAL

    print(f"[tx] 覆盖股票 {df['symbol'].nunique()} 只，"
          f"区间 {min(df['trade_date'])} ~ {max(df['trade_date'])}")

    import duckdb
    if args.db:
        db_path = Path(args.db)
    else:
        try:
            import config
            db_path = Path(config.DB_PATH)
        except Exception:  # noqa: BLE001
            db_path = _ROOT / "data_cache" / "stock_system.duckdb"

    if not args.dry_run:
        try:
            con = duckdb.connect(str(db_path), read_only=False)
            con.execute("SELECT 1 FROM fund_flow_daily_tx LIMIT 1")
        except Exception as exc:  # noqa: BLE001
            print(f"[err] 库不可写或缺表：{exc}", file=sys.stderr)
            return EXIT_ENV
        try:
            out = attach_price(con, df)
            miss = int(out["close"].isna().sum())
            if miss:
                print(f"[tx] 注意：{miss} 行在 daily_kline 无对应收盘价（close 留空）")
            n = write_rows(con, out)
            print(f"[tx] 写入 {n} 行")
            r = con.execute("""SELECT COUNT(*), COUNT(DISTINCT symbol),
                                      MIN(trade_date), MAX(trade_date)
                               FROM fund_flow_daily_tx""").fetchone()
            print(f"[tx] 表内现状：行={r[0]} 股票={r[1]} 区间={r[2]}~{r[3]}")
        finally:
            con.close()
    else:
        print("[tx] dry-run：未写库")
        print(df.head(3).to_string())

    # 资金流落库后重建派生窄表（供 daily_picks --mf 用）。
    # 🔴 必须在上面 con.close() 之后：build() 自己开读写连接，同进程双开会撞配置。
    # 🔴 **非阻断**：重建失败只告警，不影响资金流本身已落库的事实（rc 仍按 bad 定）。
    if not args.dry_run and not args.no_mf:
        try:
            from tools.build_mf_strength import build as _rebuild_mf
            print("[mf] 重建 mf_strength_daily ...")
            _rebuild_mf(db_path=str(db_path))
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] mf_strength_daily 重建失败（资金流已落库，不影响）：{exc}",
                  file=sys.stderr)

    return EXIT_OK if not bad else EXIT_PARTIAL


if __name__ == "__main__":
    raise SystemExit(main())
