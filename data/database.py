"""
DuckDB 本地数据库：存储股票历史日线数据 & 基本信息，支持高性能分析查询

数据库文件: data_cache/stock_system.duckdb
表结构:
  - daily_kline: 日线OHLCV数据 (主键: symbol + trade_date)
  - stock_info:   股票基本信息 (主键: symbol)
"""
import bisect
import time as _time
import pandas as pd
from datetime import datetime
from config import DB_PATH, BENCHMARK_INDEXES

# ── DuckDB 1.5.4 兼容：.df() 对空结果可能返回 None ──
import duckdb
_original_df = duckdb.DuckDBPyRelation.df
def _safe_df(self, *args, **kwargs):
    result = _original_df(self, *args, **kwargs)
    return result if result is not None else pd.DataFrame()
duckdb.DuckDBPyRelation.df = _safe_df


# ────────────────────────── 连接管理 ──────────────────────────

import atexit
import threading as _threading

# DuckDB 连接非线程安全：主线程(Streamlit 页面)与后台线程(资金流/调度)若共用一条
# 连接会并发争抢结果集，导致 'No open result set'/'KeyError'/'closed pending query result'
# 等随机错误。改为「每线程一条连接」(threading.local)，互不干扰。
_DB_CONNS: list = []
_DB_CONNS_LOCK = _threading.Lock()
_thread_conn = _threading.local()


class _SharedConnection:
    """DuckDB 单例连接包装。

    关键：不定义 execute() —— 让 __getattr__ 返回原始连接的 bound method，
    这样 DuckDB 的 DataFrame 自动注册（依赖 Python 调用栈）不会被包装层打断。

    进程退出时通过 atexit 自动关闭底层连接，确保 WAL 被 checkpoint 且文件锁释放。
    """

    def __init__(self, raw):
        self.__dict__["_raw"] = raw
        self.__dict__["_closed"] = False

    def close(self):
        """下游代码调用 close() 时为 no-op（保持单例存活）。
        真正的关闭只在 _do_close() 中执行（由 atexit 触发）。"""
        pass

    def _do_close(self):
        """真正关闭底层连接——仅由 atexit 调用"""
        if not self._closed:
            try:
                self._raw.close()
            except Exception:
                pass
            self.__dict__["_closed"] = True

    def __getattr__(self, name):
        return getattr(self._raw, name)

    def __setattr__(self, name, value):
        if name in ("_raw", "_closed"):
            self.__dict__[name] = value
        else:
            setattr(self._raw, name, value)


def _cleanup_connection():
    """atexit 回调：正常关闭所有线程的 DuckDB 连接，释放文件锁"""
    global _DB_CONNS
    with _DB_CONNS_LOCK:
        for c in list(_DB_CONNS):
            c._do_close()
        _DB_CONNS.clear()


atexit.register(_cleanup_connection)


def get_connection(read_only: bool = False):
    """获取 DuckDB 连接（每线程一条，隔离并发）。

    主线程/后台线程各自持有独立连接，避免共享一条连接时并发 execute/df 抢结果集。
    始终以读写模式打开，避免 DuckDB 检测到同一文件不同配置而报错。
    进程退出时 atexit 统一 checkpoint + 关闭，释放文件锁。
    """
    import duckdb

    c = getattr(_thread_conn, "_conn", None)
    if c is None:
        raw = duckdb.connect(str(DB_PATH), read_only=False)
        raw.execute("PRAGMA threads=2")
        # ✅ 2026-11-24 任务#40 结案：止血开关**已移除**。
        #
        # 移除依据（A/B 证伪实验，各抽样 200 个 symbol + 200 个 trade_date）：
        #   * 原生连接（不带 disabled_optimizers）：等值查 vs 范围查 **丢行 0/400**，
        #     单日等值查 0.001s；
        #   * 带开关连接：丢行同样 0/400，但**采样耗时 8.8s vs 2.7s（慢 3.3 倍）**
        #     ⇒ 开关已无保护价值，纯粹在拖慢每一条查询。
        #
        # 历史背景：本库 daily_kline 的行组 zone-map 统计曾过期，优化器把
        # `symbol = ?` 下推成整块跳过，静默丢行（实测 110,523 行 / 5,241 只读不到，
        # 如 get_kline('601123') 返回 0）。该故障已随库重建消失。
        #
        # 🔴 若将来再次出现「等值查少行」：先跑 tools/check_db_integrity.py。
        #    ⚠️ 该哨兵内部走 get_connection —— 若把开关重新加回，它会**恒判健康**
        #    （用止血后的连接去测止血有没有必要），属于自我掩盖，务必先移除开关再测。
        # 🔴 本开关禁用期间还掩盖过一个副作用：filter_pushdown 缺失会让
        #    `WHERE trade_date IN (...)` 无法跳过行组，退化成全表扫描 ——
        #    2026-11-24 排查 mf 因子时因此连续两次挂死 + 一次 OOM。
        c = _SharedConnection(raw)
        _thread_conn._conn = c
        with _DB_CONNS_LOCK:
            _DB_CONNS.append(c)
    return c


def _fetch_df(conn, query: str, params=()):
    """并发安全的 df 读取：改用 conn.sql(query).df()。

    conn.execute(...).df() 取的是共享连接上一次执行的"结果集"，后台线程/上次结果
    未清时会偶发 'No open result set' 或读到错误列（如 KeyError: 'data_start'）。
    conn.sql(...) 每次返回独立 relation（自带结果集），不受共享连接结果状态影响。
    """
    if params:
        return conn.sql(query, params=params).df()
    return conn.sql(query).df()


# 🔴 industry_spot 主键迁移（2026-10-15）
#    旧主键只有 ``name`` ⇒ 同行业的新快照会**覆盖**旧快照（``snapshot_date`` 也落在
#    ``DO UPDATE SET`` 里被改写），整表永远只有一天的数据（行业快照无历史）。
#    改为 ``(name, snapshot_date)`` 后才能逐日积累。DuckDB **不支持**
#    ``ALTER TABLE ... ADD PRIMARY KEY``（实测 1.5.4 抛 CatalogException:
#    'table "industry_spot" can have only one primary key'），故走
#    rename → create → copy → drop 重建（实测可行，数据可无损搬运）。
_INDUSTRY_SPOT_DDL = """
    CREATE TABLE IF NOT EXISTS industry_spot (
        name            VARCHAR(50)  NOT NULL,
        pct_change      DOUBLE,
        fund_flow       DOUBLE,
        turnover        DOUBLE,
        up_count        INTEGER,
        down_count      INTEGER,
        snapshot_date   DATE         NOT NULL,
        updated_at      TIMESTAMP    DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (name, snapshot_date)
    )
"""
_INDUSTRY_SPOT_COLS = ("name", "pct_change", "fund_flow", "turnover",
                       "up_count", "down_count", "snapshot_date", "updated_at")


def _migrate_industry_spot_pk(conn) -> None:
    """把 industry_spot 的旧主键 ``(name)`` 升级为 ``(name, snapshot_date)``（幂等）。

    只在**检测到旧主键**时才重建；已是复合主键（或表不存在）直接返回。
    """
    try:
        rows = conn.execute(
            "SELECT constraint_column_names FROM duckdb_constraints() "
            "WHERE table_name = 'industry_spot' AND constraint_type = 'PRIMARY KEY'"
        ).fetchall()
    except Exception:
        return  # 该 DuckDB 版本无 duckdb_constraints()：放弃迁移，不阻断启动
    if len(rows) != 1 or list(rows[0][0]) != ["name"]:
        return
    col_list = ", ".join(_INDUSTRY_SPOT_COLS)
    try:
        conn.execute("BEGIN")
    except Exception as e:  # 外层已开启事务时 BEGIN 会抛；此时**跳过迁移而非连累写入方**
        print(f"[database][WARN] industry_spot 主键迁移已跳过：无法开启事务（{e}）。"
              f"旧主键下行业快照将继续被覆盖，请在无外层事务的连接上重跑。")
        return
    try:
        conn.execute("DROP TABLE IF EXISTS _industry_spot_oldpk")
        conn.execute("ALTER TABLE industry_spot RENAME TO _industry_spot_oldpk")
        conn.execute(_INDUSTRY_SPOT_DDL)
        conn.execute(
            f"INSERT INTO industry_spot ({col_list}) "
            f"SELECT DISTINCT ON (name, snapshot_date) {col_list} "
            f"FROM _industry_spot_oldpk ORDER BY name, snapshot_date")
        n = conn.execute("SELECT count(*) FROM industry_spot").fetchone()[0]
        conn.execute("DROP TABLE _industry_spot_oldpk")
        conn.execute("COMMIT")
        print("[database] industry_spot 主键已迁移为 (name, snapshot_date)，"
              f"搬入 {n} 行旧快照")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _ensure_tables(conn) -> None:
    """确保核心表存在，首次调用时自动建表"""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS daily_kline (
            symbol      VARCHAR(10)   NOT NULL,
            trade_date  DATE          NOT NULL,
            open        DOUBLE,
            high        DOUBLE,
            low         DOUBLE,
            close       DOUBLE,
            volume      DOUBLE,
            amount      DOUBLE,
            source      VARCHAR(20)   DEFAULT 'akshare',
            updated_at  TIMESTAMP     DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (symbol, trade_date)
        )
    """)
    # 迁移：已有数据库可能缺少 amount 列
    try:
        conn.execute("ALTER TABLE daily_kline ADD COLUMN amount DOUBLE")
    except Exception:
        pass  # 列已存在则忽略
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stock_info (
            symbol      VARCHAR(10)   PRIMARY KEY,
            name        VARCHAR(50),
            market      VARCHAR(10),
            industry    VARCHAR(100),
            listed_date DATE,
            updated_at  TIMESTAMP     DEFAULT CURRENT_TIMESTAMP
        )
    """)
    # 自选股表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS watchlist (
            symbol      VARCHAR(10)   PRIMARY KEY,
            name        VARCHAR(50),
            added_at    TIMESTAMP     DEFAULT CURRENT_TIMESTAMP,
            note        VARCHAR(200)
        )
    """)
    # ── 交易台账（唯一权威持仓来源，取代 portfolio_state.json）──
    # 两阶段「挂单 → 结算」：
    #   * D 日 --commit 只写 status='PENDING' 的挂单（trade_date 为 NULL，plan_date=D）；
    #   * 下一次运行时按 daily_kline 取「第一个 trade_date > plan_date 的开盘价」结算回写
    #     price/trade_date/fee/amount → status='FILLED'（真实交易日 + 真实开盘价，
    #     从结构上消灭了旧实现的 'NEXT_OPEN' 魔法字符串）。
    # 为什么用自然键字符串 ledger_id 而非自增：让「同一天同一股同方向重复下单」有稳定
    #   可复现的主键（f"{side}-{plan_date}-{symbol}-{seq}"），重复导入天然幂等。
    # ⚠️ 不建任何二级索引：本仓 M9 定论 —— DuckDB 1.5.4 的扫描从不使用二级 ART 索引，
    #    一律 SEQ_SCAN + zone-map（见上方 idx_kline_* 删除说明，守卫 test_db_health_guards）。
    #    trade_ledger 只有主键 ledger_id，按它等值查走 PK 前缀即可。
    conn.execute("""
        CREATE TABLE IF NOT EXISTS trade_ledger (
            ledger_id   VARCHAR(80)  PRIMARY KEY,
            symbol      VARCHAR(10)  NOT NULL,
            name        VARCHAR(50),
            side        VARCHAR(4)   NOT NULL,     -- 'BUY' / 'SELL'
            status      VARCHAR(10)  NOT NULL DEFAULT 'PENDING',  -- 'PENDING' / 'FILLED' / 'VOID'
            plan_date   DATE         NOT NULL,     -- 计划生成日 D
            trade_date  DATE,                      -- 实际成交日；status='PENDING' 时必须为 NULL
            plan_price  DOUBLE,                    -- 计划参考价
            price       DOUBLE,                    -- 实际成交价（结算后填）
            shares      INTEGER      NOT NULL,     -- 正数
            fee         DOUBLE       DEFAULT 0,    -- 该笔费用合计
            amount      DOUBLE,                    -- price*shares
            reason      VARCHAR(40),               -- 卖出原因：止损/止盈/到期/已退市/无数据
            mode        VARCHAR(8)   NOT NULL DEFAULT 'paper',  -- 'paper' 纸面 / 'real' 实盘
            note        VARCHAR(200),
            updated_at  TIMESTAMP    DEFAULT CURRENT_TIMESTAMP
        )
    """)
    # 每日资金流向快照（同花顺源，日积月累）
    conn.execute("""
        CREATE TABLE IF NOT EXISTS fund_flow_daily (
            symbol          VARCHAR(10)   NOT NULL,
            trade_date      DATE          NOT NULL,
            price           DOUBLE,
            pct_change      DOUBLE,
            turnover_rate   DOUBLE,
            capital_inflow  DOUBLE,        -- 流入资金(元)
            capital_outflow DOUBLE,        -- 流出资金(元)
            main_net        DOUBLE,        -- 净额(元)
            turnover        DOUBLE,        -- 成交额(元)
            updated_at      TIMESTAMP     DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (symbol, trade_date)
        )
    """)
    # 为常见查询建立索引
    # ⚠️ idx_kline_symbol / idx_kline_date 已于 2026-09-30（任务 M9）删除，**不要再加回来**：
    #   * 两者 is_unique=False，唯一性由 PRIMARY KEY (symbol, trade_date) 的 ART 索引保证；
    #   * 实测体积：idx_kline_symbol 72.25 MB + idx_kline_date 71.25 MB（合计 ~143 MB，占库 ~15%）；
    #   * 删前删后 9/9 代表性查询的算子树**完全一致**（EXPLAIN (FORMAT JSON) 抽算子树 +
    #     EXPLAIN ANALYZE 均无 ART/INDEX 算子，全是 SEQ_SCAN）——单票查走 PK 前缀即可，
    #     纯日期区间靠 zone-map 顺序扫（0.5~5 ms）。DuckDB 1.5.4 的扫描从不使用二级 ART 索引。
    #   * 单调日期区间不受影响：DATE 列的行组 zone-map 已能裁剪，无需独立索引。
    #   * ⚠️ 守卫 tests/test_db_health_guards.py::test_ensure_tables_creates_no_kline_secondary_index
    #     盯着这两行不许回来。
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_ff_symbol ON fund_flow_daily(symbol)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_ff_date ON fund_flow_daily(trade_date)
    """)

    # ── 东财资金流（一次性回补最近 120 交易日，**物理隔离**于 fund_flow_daily）──
    # 🔴 为什么要独立表：同花顺与东财对「主力」的定义不同（口径不一致），
    #    混源拼成一条序列在语义上是错的。用户已拍板「双源并行、物理隔离、绝不拼接」：
    #    * fund_flow_daily      = 同花顺源，往后累积的主源（列全、可续、口径统一）；
    #    * fund_flow_daily_em   = 东财源，一次性回补近 120 交易日，仅用于初版 IC。
    #    任何下游**不得**把两张表 join / union 成单一序列。
    # 单位说明：东财接口返回的净额单位是**元**（超大单/大单/中单/小单净额同）。
    # ⚠️ 不建任何二级索引：本仓 M9 定论（DuckDB 1.5.4 扫描从不使用二级 ART 索引，
    #    一律 SEQ_SCAN + zone-map），主键 (symbol, trade_date) 的 PK 前缀已足够。
    conn.execute("""
        CREATE TABLE IF NOT EXISTS fund_flow_daily_em (
            symbol      VARCHAR(10)   NOT NULL,
            trade_date  DATE          NOT NULL,
            close       DOUBLE,
            pct_change  DOUBLE,
            main_net    DOUBLE,        -- 主力净流入-净额(元)
            xl_net      DOUBLE,        -- 超大单净流入-净额(元)
            l_net       DOUBLE,        -- 大单净流入-净额(元)
            m_net       DOUBLE,        -- 中单净流入-净额(元)
            s_net       DOUBLE,        -- 小单净流入-净额(元)
            updated_at  TIMESTAMP     DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (symbol, trade_date)
        )
    """)

    # ── 腾讯自选股资金流（一次性回补最近 120 交易日，**物理隔离**于前两张表）──
    # 🔴 为什么是三张表：同花顺 / 东财 / 腾讯对「主力」与分档的定义各不相同
    #    （东财超大单门槛高于腾讯，同一只票同一日 main_net 实测差 0.17%~2.4%），
    #    混源拼成一条序列在语义上是错的。延续用户已拍板的「双源并行、物理隔离、
    #    绝不拼接」原则，腾讯源独立成表：
    #    * fund_flow_daily      = 同花顺源，往后累积的主源（列全、可续、口径统一）；
    #    * fund_flow_daily_em   = 东财源，一次性回补近 120 交易日（2026-11-21 起停用，
    #                             腾讯源替代；历史 175 只已按用户要求清除）；
    #    * fund_flow_daily_tx   = 腾讯源，全市场近 120 交易日，用于因子研究。
    #    任何下游**不得**把三张表 join / union 成单一序列。
    # 口径：
    #   * main_net = MainNetFlow、xl_net = JumboNetFlow(超大单)、l_net = BlockNetFlow(大单)、
    #     m_net = MidNetFlow、s_net = SmallNetFlow；
    #   * 🔴 单位：``data_fund_flow`` 返回的净额**已经是元**，直接落库、**不得再乘 10000**
    #     （实测同一只票同一日：data_fund_flow 的 ``MainNetFlow=-129711286.43`` 与
    #      tool_ranking 的 ``MainNetIn=-12971.13``(万元) 完全对应，即后者×1e4=前者）；
    #   * 腾讯上游自洽性已实测：MainNetFlow == JumboNetFlow + BlockNetFlow（354/354 行精确相等）；
    #   * close / pct_change **不从腾讯取**，改由 daily_kline 前复权价派生 ——
    #     腾讯 ClosePrice 是不复权原始价，直接用会与全库前复权口径冲突。
    # ⚠️ 同样不建二级索引（理由同上）。
    conn.execute("""
        CREATE TABLE IF NOT EXISTS fund_flow_daily_tx (
            symbol      VARCHAR(10)   NOT NULL,
            trade_date  DATE          NOT NULL,
            close       DOUBLE,        -- 前复权收盘价（派生自 daily_kline）
            pct_change  DOUBLE,        -- 涨跌幅(%)（派生自 daily_kline）
            main_net    DOUBLE,        -- 主力净流入-净额(元)
            xl_net      DOUBLE,        -- 超大单净流入-净额(元)
            l_net       DOUBLE,        -- 大单净流入-净额(元)
            m_net       DOUBLE,        -- 中单净流入-净额(元)
            s_net       DOUBLE,        -- 小单净流入-净额(元)
            updated_at  TIMESTAMP     DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (symbol, trade_date)
        )
    """)

    # ── 主力资金强度（预计算窄表，供 daily_picks 的 --mf 过滤器直接用）──
    # 🔴 为什么必须预计算：现算要对 daily_kline（600 万行）做日期过滤。2026-11-24
    #    当时连接还禁用了 filter_pushdown，该条件无法跳过行组 ⇒ 退化成全表扫，
    #    单次数十秒且可致 OOM（实测连续两次挂死）。开关现已移除（见 get_connection），
    #    但预计算仍有价值：落成 59 万行窄表后查 5 天仅 2.6 万行，且口径固定可复核。
    # 口径：mf_strength = N 日累计 main_net / N 日累计 amount（N=5），比值无量纲、
    #       跨源可比（腾讯绝对值只有东财一半，不可直接比较）。
    # 🔴 本表**无自动更新链路**（源头 fund_flow_daily_tx 靠 tools/backfill_fund_flow_tx.py
    #    手工回补），因此会陈旧。下游 daily_picks._mf_extreme_set 已加「日期必须等于
    #    信号日」的闸门 —— 宁可跳过并明说，也不得拿陈旧横截面阈值过滤今日候选。
    conn.execute("""
        CREATE TABLE IF NOT EXISTS mf_strength_daily (
            trade_date  DATE        NOT NULL,
            symbol      VARCHAR(10) NOT NULL,
            mf_strength DOUBLE,      -- 5 日累计主力净流入 / 5 日累计成交额
            amount      DOUBLE,      -- 当日成交额(元)，留作复核
            PRIMARY KEY (trade_date, symbol)
        )
    """)

    # ── ML 因子缓存（compute_all_factors 结果落库，按日期+版本复用）──
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ml_factor_cache (
            trade_date      DATE          NOT NULL,
            symbol          VARCHAR(10)   NOT NULL,
            version         INTEGER       NOT NULL,
            close           DOUBLE,
            mom_5d          DOUBLE,
            mom_10d         DOUBLE,
            mom_20d         DOUBLE,
            mom_60d         DOUBLE,
            rev_5d          DOUBLE,
            ma20_dev        DOUBLE,
            ma60_dev        DOUBLE,
            ma120_dev       DOUBLE,
            dist_20d_high   DOUBLE,
            dist_20d_low    DOUBLE,
            vol_ratio_5d    DOUBLE,
            log_avg_vol_20d DOUBLE,
            daily_ret       DOUBLE,
            vol_20d         DOUBLE,
            rsi_14          DOUBLE,
            updated_at      TIMESTAMP     DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (trade_date, symbol, version)
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_mlfc_date ON ml_factor_cache(trade_date)
    """)

    # ── 复权因子：后复权累积因子 adj（稠密：每股票每交易日一行）──
    # 语义变更（2026-09-19 复权口径重构）：
    #   旧：前复权比值，前复权价 = 原始价 / factor，最后一次除权后为 1.0
    #   新：后复权累积因子，前复权价 = 原始价 × adj[d] / adj[L]
    # 为什么改：前复权以「最新」为锚，任何一次新除权都会让整条历史全部改变，
    # 存 qfq 价格/比值必然过期（实测锚点 2026-08-13 后 535 只已失效）。
    # adj 单调不减、旧值永不变 → 只需追加新交易日，永不重算历史。
    conn.execute("""
        CREATE TABLE IF NOT EXISTS adjust_factor (
            symbol      VARCHAR(10)  NOT NULL,
            trade_date  DATE         NOT NULL,
            factor      DOUBLE       NOT NULL,
            PRIMARY KEY (symbol, trade_date)
        )
    """)
    # ⚠️ 原先这里还有一个 idx_adjust_factor_symbol(symbol, trade_date)，
    # 与主键**完全相同**（2026-09-19 移除）。实测该索引占 78.2 MB 且从未被
    # 查询计划使用（EXPLAIN 无 INDEX_SCAN，DuckDB 靠 zone-map 顺序扫描，
    # 6.1M 行条件查 5~10 ms）。加上它纯属翻倍付费。

    # ── 除权除息事件（来源：本机通达信 T0002/hq_cache/gbbq，pytdx 解密）──
    # category=1 为「分红/送转方案」，其 datetime 即除权除息日（价格下跌当日）：
    #   cash_per10 = 每10股派息(元)  share_per10 = 每10股送转(股)
    #   pg_price   = 配股价(元)      pg_per10    = 每10股配股(股)
    # category=2/5/9/14 为「股本变动」，sh_before/sh_after 为前/后总股本(万股)；
    #   股本倍率 = sh_after / sh_before（=1 表示仅流通股本变化，不产生除权）
    conn.execute("""
        CREATE TABLE IF NOT EXISTS xdxr_event (
            symbol      VARCHAR(10)  NOT NULL,
            ex_date     DATE         NOT NULL,
            category    INTEGER      NOT NULL,
            cash_per10  DOUBLE,
            share_per10 DOUBLE,
            pg_price    DOUBLE,
            pg_per10    DOUBLE,
            sh_before   DOUBLE,
            sh_after    DOUBLE,
            PRIMARY KEY (symbol, ex_date, category)
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_xdxr_symbol ON xdxr_event(symbol, ex_date)
    """)

    # ── 除权因子校准记录（破产重整/债转股等「交易所口径 ≠ 简单公式」的除权）──
    # 背景：compute_adj 用简单公式算理论除权价
    #   C' = (C − 每股现金 + 配股价 × 每股配股) / (1 + 每股送转 + 每股配股)
    # 但破产重整的资本公积转增（转增股份用于抵债 / 投资人受让）交易所按加权平均价
    # 除权，不走这个公式 → 理论除权价与当日实际收盘偏离 27%~41%，远超涨跌幅限制。
    # 此类事件改用观测口径 step = C / C_obs（令除权日残留恰为 0），并在此留痕，
    # 便于审计「哪些股票的因子不是理论值、为什么」。
    conn.execute("""
        CREATE TABLE IF NOT EXISTS xdxr_calibration (
            symbol      VARCHAR,
            ex_date     DATE,
            c_prev      DOUBLE,
            c_theory    DOUBLE,
            c_obs       DOUBLE,
            step_theory DOUBLE,
            step_used   DOUBLE,
            resid       DOUBLE,
            PRIMARY KEY (symbol, ex_date)
        )
    """)

    # ── 人工标注（manual override）：限幅校准的「不校准」白名单 ──
    # 限幅校准是自动判据（|resid| > CALIB_THRESHOLD），但存在**误伤**：某些除权
    # 的简单公式口径本来就是对的，超过 25% 的残留是真实市场行为而非算错 —— 这类
    # 在数值上无法与「交易所口径不符」区分（28.0% vs 27.5%），只能靠人工标注。
    # 登记方式：python tools/build_adj_factor.py --skip-calib 000564:2021-12-31
    # 机制是通用的、可跨次重建持续生效：manual=TRUE 的行在 compute_adj 中不改写
    # step（直接用理论口径），全量重建写表时保留 manual/note，不会覆盖成 FALSE。
    # 注意：必须先查 PRAGMA table_info 判断是否缺列，不要无条件执行
    # `ALTER TABLE ... ADD COLUMN IF NOT EXISTS ... DEFAULT FALSE` —— 实测 DuckDB
    # 该语句会连同默认值一起重新施加到已有行上，把已登记的 manual=TRUE 刷回 FALSE，
    # 导致人工标注在下次启动 _ensure_tables 时静默丢失。
    _calib_cols = {r[1] for r in
                   conn.execute("PRAGMA table_info('xdxr_calibration')").fetchall()}
    if "manual" not in _calib_cols:
        conn.execute("""
            ALTER TABLE xdxr_calibration ADD COLUMN manual BOOLEAN DEFAULT FALSE
        """)
    if "note" not in _calib_cols:
        conn.execute("""
            ALTER TABLE xdxr_calibration ADD COLUMN note VARCHAR(200)
        """)

    # ── 前复权回填进度（断点续传：记录已完成股票）──
    conn.execute("""
        CREATE TABLE IF NOT EXISTS qfq_backfill_log (
            symbol        VARCHAR(10) PRIMARY KEY,
            done_at       TIMESTAMP    DEFAULT CURRENT_TIMESTAMP,
            factor_anchor DATE
        )
    """)

    # ── 选股信号记录（后验证闭环）──
    conn.execute("""
        CREATE TABLE IF NOT EXISTS signal_records (
            signal_date  DATE         NOT NULL,
            symbol       VARCHAR(10)  NOT NULL,
            name         VARCHAR(50),
            source       VARCHAR(20)  NOT NULL,
            signal_price DOUBLE,
            score        DOUBLE,
            created_at   TIMESTAMP    DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (signal_date, symbol, source)
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_signal_date ON signal_records(signal_date)
    """)

    # ── 基准指数日线（独立表，不进 daily_kline，避免与个股主键冲突）──
    # ⚠️ symbol 用市场限定形式 sh000300 / sh000905（裸 6 位会与厦门港务等个股撞码：
    #    000905 合法属于厦门港务，000300 易被误当上证指数混入个股横截面）。
    # amount 新浪指数接口不返回，允许 NULL（双写时填 NULL）。
    conn.execute("""
        CREATE TABLE IF NOT EXISTS index_daily (
            symbol      VARCHAR      NOT NULL,
            trade_date  DATE         NOT NULL,
            open        DOUBLE,
            high        DOUBLE,
            low         DOUBLE,
            close       DOUBLE,
            volume      DOUBLE,
            amount      DOUBLE,
            source      VARCHAR,
            updated_at  TIMESTAMP    DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (symbol, trade_date)
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_index_symbol ON index_daily(symbol)
    """)

    # ── 行业板块实时行情 ──
    # 🔴 主键必须是 (name, snapshot_date)：旧单列主键 (name) 会让同行业的新快照
    #    覆盖旧快照（snapshot_date 也在 DO UPDATE 里被改写）⇒ 整表永远只有一天数据。
    conn.execute(_INDUSTRY_SPOT_DDL)
    _migrate_industry_spot_pk(conn)

    # ── 行业成分股 ──
    conn.execute("""
        CREATE TABLE IF NOT EXISTS industry_stocks (
            industry_name   VARCHAR(100) NOT NULL,
            symbol          VARCHAR(10)  NOT NULL,
            stock_name      VARCHAR(50),
            updated_at      TIMESTAMP    DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (industry_name, symbol)
        )
    """)

    # ── 行业分类 PIT（申万 start_date 口径，行业前视修复的数据底座）──
    # 上游 ak.stock_industry_clf_hist_sw() 返回**含时间维度**的原始表（实测 (12929, 4)：
    #   symbol / start_date / industry_code / update_time），start_date 即该次分类的生效日。
    # 旧实现（data/screener.py 的 _build_industry_mapping）用 groupby().last() **主动丢掉了
    # 时间维度** → 回测拿「今天的行业成分」跑历史区间 = 前视 + 幸存者偏差。
    # 本表保留每只票每次分类的生效日，供 get_industry_stocks_asof 做时点还原（PIT）。
    conn.execute("""
        CREATE TABLE IF NOT EXISTS industry_class_pit (
            symbol          VARCHAR(10)  NOT NULL,
            start_date      DATE         NOT NULL,   -- 该次行业分类的生效日（申万 start_date）
            industry_code   VARCHAR(20),             -- 申万 6 位代码（原始）
            industry_name   VARCHAR(50),             -- 派生的一级行业名（= _map_sw_code_to_names(code)[0]）
            update_time     TIMESTAMP,               -- 上游 update_time（分类记录写入时间）
            updated_at      TIMESTAMP    DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (symbol, start_date)
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_icp_ind_date ON industry_class_pit(industry_name, start_date)
    """)

    # ── 财务指标（按 stock + report_period 唯一） ──
    conn.execute("""
        CREATE TABLE IF NOT EXISTS financial_data (
            symbol          VARCHAR(10)  NOT NULL,
            report_period   VARCHAR(20)  NOT NULL,
            roe             DOUBLE,
            roa             DOUBLE,
            gross_margin    DOUBLE,
            net_margin      DOUBLE,
            revenue_yoy     DOUBLE,
            profit_yoy      DOUBLE,
            debt_ratio      DOUBLE,
            eps             DOUBLE,
            bps             DOUBLE,
            current_ratio   DOUBLE,
            quick_ratio     DOUBLE,
            total_assets    DOUBLE,
            revenue         DOUBLE,
            net_profit      DOUBLE,
            announce_date   VARCHAR(20),
            updated_at      TIMESTAMP    DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (symbol, report_period)
        )
    """)
    # 迁移：老库无 announce_date（财报实际披露日，PIT 用）列。沿用 xdxr_calibration
    # 的推荐姿势 —— 先 PRAGMA 判断缺列再 ALTER（DuckDB 不支持 ADD COLUMN IF NOT EXISTS）。
    _fin_cols = {r[1] for r in
                 conn.execute("PRAGMA table_info('financial_data')").fetchall()}
    if "announce_date" not in _fin_cols:
        conn.execute("ALTER TABLE financial_data ADD COLUMN announce_date VARCHAR(20)")

    # ── 涨停板池（pool_type: zt/strong/broken/previous） ──
    conn.execute("""
        CREATE TABLE IF NOT EXISTS zt_pool_daily (
            symbol          VARCHAR(10)  NOT NULL,
            trade_date      DATE         NOT NULL,
            pool_type       VARCHAR(10)  NOT NULL,
            name            VARCHAR(50),
            price           DOUBLE,
            pct_change      DOUBLE,
            turnover_rate   DOUBLE,
            industry        VARCHAR(50),
            seal_fund       DOUBLE,
            zt_time         VARCHAR(10),
            break_count     INTEGER,
            consecutive_days INTEGER,
            updated_at      TIMESTAMP    DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (symbol, trade_date, pool_type)
        )
    """)

    # ── 龙虎榜日数据 ──
    conn.execute("""
        CREATE TABLE IF NOT EXISTS lhb_daily (
            symbol          VARCHAR(10)  NOT NULL,
            trade_date      DATE         NOT NULL,
            name            VARCHAR(50),
            close           DOUBLE,
            pct_change      DOUBLE,
            turnover        DOUBLE,
            net_buy         DOUBLE,
            inst_buy        DOUBLE,
            inst_sell       DOUBLE,
            accum_buy       DOUBLE,
            accum_sell      DOUBLE,
            buy_seat_count  INTEGER,
            sell_seat_count INTEGER,
            onboard_days    INTEGER,
            reason          VARCHAR(200),
            updated_at      TIMESTAMP    DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (symbol, trade_date)
        )
    """)

    # ── 融资融券 ──
    conn.execute("""
        CREATE TABLE IF NOT EXISTS margin_data (
            trade_date      DATE         NOT NULL,
            market          VARCHAR(10)  NOT NULL,
            margin_balance  DOUBLE,
            margin_buy      DOUBLE,
            short_balance   DOUBLE,
            short_sell      DOUBLE,
            net_margin      DOUBLE,
            updated_at      TIMESTAMP    DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (trade_date, market)
        )
    """)

    # ── 北向资金日数据 ──
    conn.execute("""
        CREATE TABLE IF NOT EXISTS northbound_flow (
            trade_date      DATE         PRIMARY KEY,
            total_buy       DOUBLE,
            total_sell      DOUBLE,
            net_flow        DOUBLE,
            sh_buy          DOUBLE,
            sh_sell         DOUBLE,
            sz_buy          DOUBLE,
            sz_sell         DOUBLE,
            updated_at      TIMESTAMP    DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # ── 北向市场汇总（沪深港通当日分板块汇总，4 行/日）──
    # 与 northbound_flow 是**两个互不相干的实体**（后者=日总成交额，1 行/日），
    # 无任何一列可互相推导 ⇒ 物理隔离、严禁拼接（同 fund_flow_daily ↔ fund_flow_daily_em）。
    # PK = (trade_date, board)：上游 ``(交易日, 板块)`` dup=0（akshare 实调验证）。
    conn.execute("""
        CREATE TABLE IF NOT EXISTS northbound_summary (
            trade_date    DATE        NOT NULL,
            board         VARCHAR(20) NOT NULL,
            channel       VARCHAR(20),
            direction     VARCHAR(10),
            status_code   INTEGER,
            net_buy       DOUBLE,
            net_inflow    DOUBLE,
            balance       DOUBLE,
            up_count      INTEGER,
            flat_count    INTEGER,
            down_count    INTEGER,
            related_index VARCHAR(20),
            index_pct     DOUBLE,
            updated_at    TIMESTAMP   DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (trade_date, board)
        )
    """)

    # ── 盈利能力快照 ──
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stock_profitability (
            symbol          VARCHAR(10)  PRIMARY KEY,
            name            VARCHAR(50),
            roe             DOUBLE,
            net_profit_growth DOUBLE,
            gross_margin    DOUBLE,
            net_margin      DOUBLE,
            revenue_growth  DOUBLE,
            eps             DOUBLE,
            bps             DOUBLE,
            report_date     VARCHAR(20),
            announce_date   VARCHAR(20),
            updated_at      TIMESTAMP    DEFAULT CURRENT_TIMESTAMP
        )
    """)
    # 迁移：老库无 announce_date（财报实际披露日，PIT 用）列。PRAGMA 判断缺列再 ALTER
    # （DuckDB 不支持 ADD COLUMN IF NOT EXISTS，见上方 xdxr_calibration 注释）。
    _prof_cols = {r[1] for r in
                  conn.execute("PRAGMA table_info('stock_profitability')").fetchall()}
    if "announce_date" not in _prof_cols:
        conn.execute(
            "ALTER TABLE stock_profitability ADD COLUMN announce_date VARCHAR(20)")

    # ── 股票新闻 ──
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stock_news (
            symbol          VARCHAR(10)  NOT NULL,
            pub_date        DATE         NOT NULL,
            title           VARCHAR(500),
            source          VARCHAR(100),
            sentiment_score DOUBLE,
            updated_at      TIMESTAMP    DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (symbol, pub_date, title)
        )
    """)

    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_fd_symbol ON financial_data(symbol)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_zt_date ON zt_pool_daily(trade_date)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_lhb_date ON lhb_daily(trade_date)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_is_industry ON industry_stocks(industry_name)
    """)


# ────────────────────────── 写入操作 ──────────────────────────

def _build_kline_upsert_sql(cols: list[str]) -> str:
    """构造 daily_kline 的 UPSERT 语句。

    amount 用 COALESCE 守卫：``NULL 永不覆盖非 NULL``（历史缺陷：INSERT OR REPLACE
    整行替换会把已有成交额覆盖回 NULL）；其余列由新数据覆盖。冲突键 (symbol, trade_date)。
    """
    set_clause = ", ".join(
        ("amount = COALESCE(excluded.amount, daily_kline.amount)"
         if c == "amount" else f"{c} = excluded.{c}")
        for c in cols if c not in ("symbol", "trade_date"))
    return (f"INSERT INTO daily_kline ({', '.join(cols)}) "
            f"SELECT {', '.join(cols)} FROM w "
            f"ON CONFLICT (symbol, trade_date) DO UPDATE SET {set_clause}")


def _write_kline_df(conn, write_df: pd.DataFrame) -> int:
    """统一 daily_kline 写入口：按 (symbol, trade_date) 排序后「单连接单事务」写入。

    背景（任务 #40/#47）：daily_kline 曾因逐只、乱序、小批量 INSERT OR REPLACE 追加，
    使行组 zone-map 统计与数据失配，导致等值查询静默丢行。此处改为排序 + 单事务，
    减少行组乱序，降低复发概率。

    2026-10 修复（amount 覆盖缺陷）：原先此处用 ``INSERT OR REPLACE`` 整行替换，当同
    ``(symbol, trade_date)`` 重写时会把**已有真实 amount 覆盖回 NULL**（上游 df 缺
    amount 时兜底写 None；告警只提示、不阻止，历史静默制造 20,717 行 NULL）。现改为
    ``ON CONFLICT (symbol, trade_date) DO UPDATE``，并对 amount 施加
    ``amount = COALESCE(excluded.amount, daily_kline.amount)``：库内已有非 NULL 成交额
    永不被 NULL 覆盖，而库内为 NULL 时又能被新的非空值填上；其余列仍由新数据覆盖。
    """
    if write_df is None or write_df.empty:
        return 0
    # 🔴 索引名可能与列名冲突：调用方若传入 index.name == 'trade_date' 的 DataFrame
    # （get_kline 返回的正是这种），下面 sort_values('trade_date') 会抛
    # "ValueError: 'trade_date' is both an index level and a column label"。
    # 统一清掉索引名，避免每个调用方各自踩坑。
    if write_df.index.name is not None:
        write_df = write_df.rename_axis(None)
    sort_cols = [c for c in ("symbol", "trade_date") if c in write_df.columns]
    w = write_df.sort_values(sort_cols) if sort_cols else write_df
    conn.execute("BEGIN")
    try:
        conn.execute(_build_kline_upsert_sql(list(w.columns)))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return len(w)


# 🔴 「写入口静默丢列」防线：这些 source 的上游本应带成交额 amount。若写进来的 df
# 没有 amount 列，insert_kline* 会兜底写 None —— 历史上正是如此静默制造了
# 20,717 行 NULL（2026-09-15~18 / 09-28），数周无人发现。
# 现改为「每个 source 只警告一次」，让这类缺陷当天可见。
# 根因修在 data/sync.py 与 data/fetcher.py（保留 amount）；本告警是纵深防御。
# 不含 yfinance：其上游（yf.Ticker.history）本就没有成交额字段。
_SOURCES_REQUIRING_AMOUNT = ("akshare", "tdx", "qfq")
_AMOUNT_MISSING_WARNED: set[str] = set()


def _warn_missing_amount(source: str) -> None:
    """df 缺 amount 列且 source 本应带成交额时，只打印一次告警（按 source 去重）。

    只做告警，**不改变任何返回值与数据行为**（兜底仍写 None）。
    """
    if source not in _SOURCES_REQUIRING_AMOUNT:
        return
    if source in _AMOUNT_MISSING_WARNED:
        return
    _AMOUNT_MISSING_WARNED.add(source)
    print(f"[database][WARN] source={source!r} 写入的 df 缺少 amount 列，"
          f"daily_kline.amount 将被写成 NULL（写入口静默丢列防线）。"
          f"请检查上游取数是否裁掉了 amount；已污染数据可用 "
          f"tools/backfill_kline_amount.py 回填。")


def insert_kline(symbol: str, df: pd.DataFrame, source: str = "akshare") -> int:
    """
    将一只股票的日线数据写入 daily_kline 表（upsert 语义：主键冲突时更新）。

    参数:
        symbol: 股票代码
        df: 包含 [open, high, low, close, volume] 的 DataFrame，index 为 date；
            可选含 amount（成交额/元，TDX 源有，akshare 源无）
        source: 数据来源

    返回:
        写入行数
    """
    if df.empty:
        return 0

    conn = get_connection()
    try:
        _ensure_tables(conn)

        # 准备写入数据（含 amount 如果存在）
        base_cols = ["open", "high", "low", "close", "volume"]
        if "amount" in df.columns:
            base_cols.append("amount")
        write_df = df[base_cols].copy()
        # 兼容无 amount 的数据源（akshare），SQL 引用 amount 需要有此列
        if "amount" not in write_df.columns:
            write_df["amount"] = None
            _warn_missing_amount(source)
        write_df["symbol"] = symbol
        write_df["source"] = source
        write_df["trade_date"] = write_df.index  # index 是 date
        write_df["updated_at"] = datetime.now()

        return _write_kline_df(conn, write_df)
    finally:
        conn.close()


def insert_kline_batch(records: list[dict]) -> int:
    """
    批量写入多只股票的日线数据（合并为一次排序写入，单连接单事务）。

    参数:
        records: [{"symbol": "600036", "df": DataFrame, "source": "akshare"}, ...]

    返回:
        总写入行数
    """
    frames = []
    now = datetime.now()
    for rec in records:
        df = rec.get("df")
        if df is None or df.empty:
            continue
        base_cols = ["open", "high", "low", "close", "volume"]
        if "amount" in df.columns:
            base_cols.append("amount")
        write_df = df[base_cols].copy()
        if "amount" not in write_df.columns:
            write_df["amount"] = None
            _warn_missing_amount(rec.get("source", "akshare"))
        write_df["symbol"] = rec["symbol"]
        write_df["source"] = rec.get("source", "akshare")
        write_df["trade_date"] = write_df.index
        write_df["updated_at"] = now
        frames.append(write_df)

    if not frames:
        return 0

    combined = pd.concat(frames, ignore_index=True)
    conn = get_connection()
    try:
        _ensure_tables(conn)
        return _write_kline_df(conn, combined)
    finally:
        conn.close()


def upsert_stock_info(symbol: str, name: str = None, market: str = None,
                      industry: str = None, listed_date: str = None) -> None:
    """更新或插入股票基本信息"""
    conn = get_connection()
    try:
        _ensure_tables(conn)
        conn.execute("""
            INSERT OR REPLACE INTO stock_info (symbol, name, market, industry, listed_date, updated_at)
            VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        """, [symbol, name, market, industry, listed_date])
    finally:
        conn.close()


def delete_kline(symbol: str, before_date: str = None) -> int:
    """
    删除某只股票的日线数据。

    参数:
        symbol: 股票代码
        before_date: 若指定，只删除该日期之前的数据

    返回:
        删除行数
    """
    conn = get_connection()
    try:
        # 用 trim(symbol)=? 而非 symbol=?：后者在 filter_pushdown 下推时可能因
        # 过期行组统计整块跳过、静默少删（任务 #40/#47）。trim 形状不被错误下推。
        if before_date:
            result = conn.execute(
                "DELETE FROM daily_kline WHERE trim(symbol) = ? AND trade_date < ?",
                [symbol, before_date]
            )
        else:
            result = conn.execute("DELETE FROM daily_kline WHERE trim(symbol) = ?", [symbol])
        return result.fetchall()[0][0] if result else 0
    finally:
        conn.close()


# ════════════════ 复权因子 & 前复权回填（方案B） ════════════════

def _symbol_to_sina(symbol: str) -> str:
    """6 位代码 → 新浪格式 sh600036 / sz000001 / bj8xxxxx"""
    s = str(symbol).strip().zfill(6)
    if s.startswith(("6", "5", "9")):
        return f"sh{s}"
    elif s.startswith(("0", "3", "2")):
        return f"sz{s}"
    elif s.startswith(("4", "8")):
        return f"bj{s}"
    return s


# ── 基准指数注册表（单一事实来源来自 config.BENCHMARK_INDEXES）──
# 仅沪深300 / 中证500 两个；用户拍板不加中证1000/中证全指。
INDEX_SYMBOLS = BENCHMARK_INDEXES


def resolve_index_symbol(code: str) -> str:
    """把基准指数 code 解析为市场限定形式 'sh000300' / 'sh000905'。

    支持输入：裸 6 位 '000300'、市场限定 'sh000300'、中文名 '沪深300'。
    未知 code **明确抛 ValueError**（不猜测、不写成 sz000300 取错标的）。
    """
    if code is None:
        raise ValueError("基准指数 code 不能为空")
    c = str(code).strip()
    # 中文名 -> 查注册表
    for _code, (_sym, _name) in INDEX_SYMBOLS.items():
        if c == _name:
            return _sym
    # 市场限定形式 sh000300 -> 校验在注册表中
    if c.lower().startswith(("sh", "sz", "bj")):
        for _code, (_sym, _name) in INDEX_SYMBOLS.items():
            if c.lower() == _sym:
                return _sym
        raise ValueError(f"未知基准指数代码: {code!r}（注册表不含 {c!r}）")
    # 裸 6 位代码
    if c.isdigit() and len(c) == 6:
        if c in INDEX_SYMBOLS:
            return INDEX_SYMBOLS[c][0]
        raise ValueError(f"未知基准指数代码: {code!r}（注册表不含 {c!r}）")
    raise ValueError(f"无法解析基准指数代码: {code!r}")



class NoFactorData(Exception):
    """新浪无该股数据或复权因子（退市/指数/特殊代码），无需复权（原始价即前复权价）。"""


def fetch_adjust_factor(symbol: str) -> pd.DataFrame | None:
    """
    从 AKShare 拉取前复权因子（date, factor，事件级稀疏）。

    返回按 date 升序的 DataFrame；
    - 新浪无此股数据/无复权因子 → 抛 NoFactorData（调用方标记「无需复权」）
    - 网络/临时错误 → 返回 None（调用方保留待重试）
    """
    import akshare as ak
    try:
        raw = ak.stock_zh_a_daily(
            symbol=_symbol_to_sina(symbol),
            start_date="19900101",
            end_date=datetime.now().strftime("%Y%m%d"),
            adjust="qfq-factor",
        )
    except (SyntaxError, ValueError):
        # SyntaxError: 新浪对退市/特殊代码返回空/异常数据，AKShare 解析失败
        # ValueError: "sina hfq factor not available" 等 —— 无复权因子
        raise NoFactorData(symbol)
    except Exception:
        return None
    if raw is None or raw.empty:
        # 返回空：无除权事件（如新股），也无需复权
        raise NoFactorData(symbol)
    df = raw.copy()
    df["date"] = pd.to_datetime(df["date"]).astype("datetime64[ns]")
    df["factor"] = pd.to_numeric(df["qfq_factor"], errors="coerce")
    df = df.dropna(subset=["factor"])
    if "qfq_factor" in df.columns:
        df = df.drop(columns=["qfq_factor"])
    return df[["date", "factor"]].sort_values("date").reset_index(drop=True)


def apply_qfq_factor(kline: pd.DataFrame, factor_df: pd.DataFrame) -> pd.DataFrame:
    """
    将前复权因子应用到原始 OHLC：前复权价 = 原始价 / 因子（仅缩放价格，volume/amount 不变）。
    kline: index 为 trade_date，含 open/high/low/close
    factor_df: 含 date, factor（升序，事件级）
    """
    if kline.empty or factor_df is None or factor_df.empty:
        return kline
    df = kline.copy()
    idx = pd.DataFrame({"date": df.index}).reset_index(drop=True)
    idx["date"] = pd.to_datetime(idx["date"]).astype("datetime64[ns]")
    m = pd.merge_asof(idx, factor_df, on="date", direction="backward")
    factor = pd.Series(m["factor"].values, index=df.index)
    for col in ("open", "high", "low", "close"):
        if col in df.columns:
            df[col] = (df[col] / factor).round(4)
    return df


def backfill_qfq(symbols: list[str] | None = None, resume: bool = True,
                 progress_cb=None, max_stocks: int | None = None) -> dict:
    """
    🔴 已废弃（2026-09-19 复权口径重构），保留签名仅为兼容旧调用方。

    废弃原因：本函数把 akshare 的 qfq 因子套到 daily_kline 上
    （前复权 = 原始价 / 因子）。而重构后 **daily_kline 里存的已经是前复权价**，
    再跑一次会对前复权价**二次缩放**，直接把全库价格毁掉。
    同时它依赖联网逐只抓因子（5,000+ 次请求、易断、且锚点会过期）。

    现在的正确流程（全程本地、秒级）：
        1) python tools/build_xdxr_from_gbbq.py   # 解析本机通达信 gbbq → 除权事件
        2) python tools/build_adj_factor.py       # 算后复权因子 adj
        3) python tools/materialize_qfq.py        # 把原始价物化为前复权价（一次性）
        4) python tools/refresh_qfq.py            # 日常增量刷新（新除权后重算）

    返回: {"done": 0, "skipped": 0, "errors": [...], "total": 0,
           "deprecated": True, "message": "..."}
    """
    msg = ("「前复权回填」已废弃：daily_kline 存储的已是前复权价，"
           "重复执行会造成二次缩放。如需刷新复权，请运行 tools/refresh_qfq.py。")
    return {"done": 0, "no_adjust": 0, "skipped": 0, "errors": [],
            "total": 0, "deprecated": True, "message": msg}


# ════════════════ 选股信号记录（后验证闭环） ════════════════

def insert_signal_records(records: list[dict]) -> int:
    """批量插入信号记录。records 每项含 signal_date/symbol/name/source/signal_price/score。

    用 DataFrame 批量 `INSERT OR REPLACE ... BY NAME`（配合 DuckDB 自动注册），
    替代逐条 execute，写路径性能更好。created_at 走列默认值。
    """
    if not records:
        return 0
    write_df = pd.DataFrame(records).reindex(
        columns=["signal_date", "symbol", "name", "source", "signal_price", "score"])
    if write_df.empty:
        return 0
    conn = get_connection()
    try:
        _ensure_tables(conn)
        conn.execute(
            "INSERT OR REPLACE INTO signal_records BY NAME SELECT * FROM write_df")
        return len(write_df)
    finally:
        conn.close()


def get_signal_records(source: str = None, start: str = None, end: str = None) -> pd.DataFrame:
    """读取信号记录（按日期倒序）。"""
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "signal_records"):
            return pd.DataFrame()
        where = []
        params = []
        if source:
            where.append("source = ?")
            params.append(source)
        if start:
            where.append("signal_date >= ?")
            params.append(start)
        if end:
            where.append("signal_date <= ?")
            params.append(end)
        q = ("SELECT signal_date, symbol, name, source, signal_price, score "
             "FROM signal_records")
        if where:
            q += " WHERE " + " AND ".join(where)
        q += " ORDER BY signal_date DESC, symbol"
        df = _fetch_df(conn, q, params)
        if df is None or df.empty:
            return pd.DataFrame()
        df["signal_date"] = pd.to_datetime(df["signal_date"])
        return df
    finally:
        conn.close()


# ────────────────────────── 资金流向快照 ──────────────────────────

def _ensure_trade_dates_are_trading_days(conn, trade_dates,
                                         subject: str = "资金流快照归属日") -> None:
    """守卫(a)：校验待写入的每个归属日都落在 ``daily_kline`` 交易日历内。

    归属日与日线同源，**只允许真实交易日**。任何落在非交易日
    （周末 / 节假日，或 wall-clock 兜底产生的日期）的归属日都说明上游判定失效，
    必须**响亮失败**而非静默写入脏数据。

    响度要求（本函数灵魂）：
      * ``daily_kline`` 表不存在 → ``ValueError``（配置错误不能静默放行）；
      * 任一日期的 ``SELECT 1 FROM daily_kline WHERE trade_date = ?`` 查不到 →
        ``ValueError``，消息中**点名具体日期**。
      * **不做**「日历为空就放行」的宽容分支（那等于把洞留着）。

    :param conn: 已打开的 DuckDB 连接（与写入同一条）。
    :param trade_dates: 待写入归属日序列（``str`` / ``datetime.date`` 皆可）。
    :param subject: 报错文案里的主语。默认值刻意保持为「资金流快照归属日」，
        使既有调用方的报错文案**逐字节不变**；新增调用方（如涨停池）可传自己的主语。
    :raises ValueError: 日历表缺失，或存在非交易日归属日。
    """
    table = conn.execute(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_schema='main' AND table_name='daily_kline'").fetchone()
    if not table:
        raise ValueError(
            f"无法校验{subject}：daily_kline 交易日历表不存在（配置错误，拒绝写入）")

    normalized = []
    for v in trade_dates:
        if v is None:
            raise ValueError(f"{subject}存在空值（trade_date 不得为空），拒绝写入")
        s = str(v).strip()[:10]
        if s not in normalized:
            normalized.append(s)

    bad = [d for d in sorted(normalized)
           if conn.execute(
               "SELECT 1 FROM daily_kline WHERE trade_date = ? LIMIT 1", [d]
           ).fetchone() is None]
    if bad:
        raise ValueError(
            f"{subject}必须是真实交易日（须在 daily_kline 日历内），"
            f"以下日期不在日历中（非交易日 / 不在 daily_kline 日历内）：{', '.join(bad)}")


class StaleSnapshotError(ValueError):
    """拒写异常：待写入的资金流快照与库内最近交易日**整日完全相同**（陈旧副本）。

    继承自 :class:`ValueError`，语义为「写入被拒绝」，而非数据本身错误。当上游
    （同花顺）页面盘后尚未刷新、原样返回上一交易日的数据、而归属日却取到了新的
    交易日时，本异常会在 ``insert_fund_flow_snapshot`` 落库**之前**抛出，保证一行不写。
    """


# 判定「整日陈旧副本」的实测依据（2026-10-07，生产库 data_cache/stock_system.duckdb，27 个日期）：
#   逐相邻日配对，计算「两日共同个股中 7 个值字段全等」的比例 identical/compared ——
#   * 6 个真实陈旧对 = 1.0000（5191/5191、5200/5200、5204/5204、5204/5204、5207/5207、
#     5209/5209），日期 2026-06-24 / 08-07 / 08-14 / 08-20 / 09-10 / 09-18，
#     均为前一交易日的原样拷贝；
#   * 其余 20 个真实日对 <= 0.0002（最多 1 只/5210 只相同）。
#   两者相差约 5000 倍，故阈值 0.90 绝对安全（既不漏杀陈旧，也不误杀真数据）。
_STALE_COMPARE_COLS = ("price", "pct_change", "turnover_rate",
                       "capital_inflow", "capital_outflow", "main_net", "turnover")
STALE_IDENTICAL_FRACTION = 0.90
STALE_MIN_COMPARABLE = 100


def _reject_stale_snapshot(conn, w: pd.DataFrame) -> None:
    """守卫(d)：拒绝写入「与库内最近交易日整日完全相同」的陈旧快照。

    机制（见 ``docs/fund_flow_backfill_runbook.md`` §9.5）：``(3.5)`` 步的归属日取
    ``daily_kline.MAX(trade_date)``，把「日线已入库」当作「资金流已更新」；但同花顺页面
    在盘后某时点前仍返回**上一交易日**的数据，于是「新日期 + 旧数据」被静默写入 ——
    这是一种守卫(a) 拦不住的脏（归属日确为真实交易日）。

    判定（只读、不写库）：
      * 本批归属日不唯一（含多个日期）→ 无「前一天」概念，放行；
      * 库内无更早日期（首个快照）→ 无证据，放行；
      * 两日共同个股 < :data:`STALE_MIN_COMPARABLE` → 证据不足，放行；
      * 共同个股中 7 个值字段**全等**的比例 >= :data:`STALE_IDENTICAL_FRACTION`
        → 抛 :class:`StaleSnapshotError`（点名两个日期、比例、阈值与计数）。

    🔴 比较在 **pandas** 中进行（不在 SQL 里）：待写批次 ``w`` 是调用方局部变量，
    DuckDB 的 replacement scan 无法跨函数看到它，故先在 SQL 侧取基线、再在内存侧比对。

    :param conn: 已打开的 DuckDB 连接（与写入同一条）。
    :param w: 已规整列名、含 ``symbol`` 与 7 个值字段的待写批次。
    :raises StaleSnapshotError: 判定为前一交易日的整日陈旧副本。
    """
    dates = sorted({str(d)[:10] for d in w["trade_date"].tolist()})
    if len(dates) != 1:
        return                       # 多日期批次无「前一天」概念，不判
    target = dates[0]

    row = conn.execute(
        "SELECT MAX(trade_date) FROM fund_flow_daily WHERE trade_date < ?::DATE",
        [target]).fetchone()
    if row is None or row[0] is None:
        return                       # 首个快照：无基线可判
    prev_str = str(row[0])[:10]

    base = conn.execute(
        "SELECT symbol, " + ", ".join(_STALE_COMPARE_COLS)
        + " FROM fund_flow_daily WHERE trade_date = ?::DATE", [prev_str]).df()
    if base is None or base.empty:
        return

    new = w[["symbol"] + list(_STALE_COMPARE_COLS)].copy()
    new["symbol"] = new["symbol"].astype(str)
    base["symbol"] = base["symbol"].astype(str)
    merged = new.merge(base, on="symbol", how="inner", suffixes=("_n", "_o"))
    if len(merged) < STALE_MIN_COMPARABLE:
        return                       # 共同个股太少，证据不足

    same = None
    for c in _STALE_COMPARE_COLS:
        eq = merged[f"{c}_n"].eq(merged[f"{c}_o"])
        both_na = merged[f"{c}_n"].isna() & merged[f"{c}_o"].isna()
        same = (eq | both_na) if same is None else (same & (eq | both_na))
    n_identical = int(same.sum())
    frac = n_identical / len(merged)
    if frac >= STALE_IDENTICAL_FRACTION:
        raise StaleSnapshotError(
            f"拒写陈旧快照：本批归属日 {target} 与库内最近交易日 {prev_str} 的"
            f"共同个股中 {frac * 100:.2f}% 完全一致（{n_identical}/{len(merged)}），"
            f"达到陈旧阈值 {STALE_IDENTICAL_FRACTION * 100:.0f}%，"
            f"判定为前一交易日的整日陈旧副本，未写入任何数据")


def insert_fund_flow_snapshot(df: pd.DataFrame, trade_date: str = None) -> int:
    """将每日资金流向快照写入 fund_flow_daily 表（upsert）。

    写前经两道**无条件**守卫：
      * 守卫(a) —— 归属日必须落在 ``daily_kline`` 交易日历内；
      * 守卫(d) —— 若本批与库内最近交易日**整日完全相同**（同花顺盘后未刷新返回的
        整日陈旧副本），抛 :class:`StaleSnapshotError` 拒写。
    ``force`` 只决定「是否抓取」，绝不授权写陈旧数据，故守卫不可被 force 绕过。
    """
    if df is None or df.empty:
        return 0
    conn = get_connection()
    try:
        _ensure_tables(conn)
        w = df.copy()
        w = w.rename(columns={
            "code": "symbol",
            "main_capital": "main_net",
        })
        if trade_date:
            w["trade_date"] = trade_date
        elif "trade_date" not in w.columns:
            w["trade_date"] = datetime.now().strftime("%Y-%m-%d")
        # Keep only needed columns
        needed = ["symbol", "trade_date", "price", "pct_change",
                   "turnover_rate", "capital_inflow", "capital_outflow",
                   "main_net", "turnover"]
        for c in needed:
            if c not in w.columns:
                w[c] = 0
        w = w[needed]
        w["updated_at"] = datetime.now()

        # 🔴 守卫(a)：归属日必须是真实交易日 —— 在此拦下所有非交易日（含 wall-clock 兜底）。
        _ensure_trade_dates_are_trading_days(conn, w["trade_date"])
        # 🔴 守卫(d)：拒绝写入与库内最近交易日整日完全相同的陈旧快照。
        #    无条件生效（force 只决定「是否抓取」，绝不能授权写陈旧数据），
        #    且在 BEGIN 之前，故一旦拒写则一行不落库。
        _reject_stale_snapshot(conn, w)

        began = False
        try:
            conn.execute("BEGIN")
            began = True
            conn.execute("""
                INSERT OR REPLACE INTO fund_flow_daily
                    (symbol, trade_date, price, pct_change, turnover_rate,
                     capital_inflow, capital_outflow, main_net, turnover, updated_at)
                SELECT symbol, trade_date::DATE, price, pct_change, turnover_rate,
                       capital_inflow, capital_outflow, main_net, turnover, updated_at
                FROM w
            """)
            conn.execute("COMMIT")
            return len(w)
        except Exception:
            if began:                   # 未开启事务（如校验前抛错）时不得回滚，否则掩盖真实异常
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


# ────────────────────────── ML 因子缓存 ──────────────────────────

# 与 compute_all_factors 的 SQL 输出保持一致（不含 symbol/trade_date/version/updated_at）
_ML_FACTOR_COLS = [
    "close", "mom_5d", "mom_10d", "mom_20d", "mom_60d", "rev_5d",
    "ma20_dev", "ma60_dev", "ma120_dev", "dist_20d_high", "dist_20d_low",
    "vol_ratio_5d", "log_avg_vol_20d", "daily_ret", "vol_20d", "rsi_14",
]


def save_ml_factor_cache(df: pd.DataFrame, trade_date: str, version: int = 1) -> int:
    """将全市场因子截面数据落库缓存（upsert，同一 (trade_date, symbol) 覆盖）。

    返回写入行数。失败抛异常（调用方自行兜底）。
    """
    if df is None or df.empty:
        return 0
    conn = get_connection()
    try:
        _ensure_tables(conn)
        w = df.copy()
        if "code" in w.columns:
            w = w.rename(columns={"code": "symbol"})
        if "symbol" not in w.columns:
            return 0
        w["trade_date"] = trade_date
        w["version"] = int(version)
        cols = ["symbol", "trade_date", "version"] + \
               [c for c in _ML_FACTOR_COLS if c in w.columns]
        w = w[cols]

        conn.execute("BEGIN")
        conn.execute(f"""
            INSERT OR REPLACE INTO ml_factor_cache ({", ".join(cols)})
            SELECT {", ".join(cols)} FROM w
        """)
        conn.execute("COMMIT")
        return len(w)
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()


def load_ml_factor_cache(trade_date: str, version: int = 1) -> pd.DataFrame | None:
    """读取某交易日的缓存因子截面；无缓存/表不存在返回 None。

    返回列与 compute_all_factors 输出一致（不含 version/updated_at）。
    """
    conn = get_connection()
    try:
        if not _table_exists(conn, "ml_factor_cache"):
            return None
        sel = ", ".join(["trade_date", "symbol"] + _ML_FACTOR_COLS)
        df = conn.execute(
            f"SELECT {sel} FROM ml_factor_cache WHERE trade_date = ? AND version = ?",
            [trade_date, int(version)],
        ).df()
        if df is None or df.empty:
            return None
        df["symbol"] = df["symbol"].astype(str)
        return df
    except Exception:
        return None
    finally:
        conn.close()


def get_fund_flow_history(symbol: str, limit: int = 120) -> pd.DataFrame:
    """
    读取单只股票的历史资金流向数据。
    返回: [trade_date, price, pct_change, turnover_rate,
            capital_inflow, capital_outflow, main_net, turnover]
    """
    conn = get_connection(read_only=True)
    try:
        df = conn.execute("""
            SELECT trade_date, price, pct_change, turnover_rate,
                   capital_inflow, capital_outflow, main_net, turnover
            FROM fund_flow_daily
            WHERE symbol = ?
            ORDER BY trade_date DESC
            LIMIT ?
        """, [symbol, limit]).df()
        if not df.empty:
            df["trade_date"] = pd.to_datetime(df["trade_date"])
            df = df.sort_values("trade_date")
        return df
    finally:
        conn.close()


def get_fund_flow_latest_date() -> str | None:
    """获取资金流向表中的最新日期"""
    conn = get_connection(read_only=True)
    try:
        r = conn.execute("SELECT MAX(trade_date) FROM fund_flow_daily").fetchone()
        return str(r[0]) if r and r[0] else None
    finally:
        conn.close()


def get_fund_flow_ranking(date: str = None, sort_by: str = "main_net",
                           ascending: bool = False, limit: int = 50) -> pd.DataFrame:
    """
    获取资金流向排名。date=None 取最新日期。
    sort_by: main_net / capital_inflow / turnover
    """
    conn = get_connection(read_only=True)
    try:
        if date is None:
            date = get_fund_flow_latest_date()
        if date is None:
            return pd.DataFrame()
        order_dir = "ASC" if ascending else "DESC"
        col = sort_by if sort_by in ("main_net", "capital_inflow", "turnover") else "main_net"
        df = conn.execute(f"""
            SELECT symbol, price, pct_change, turnover_rate,
                   capital_inflow, capital_outflow, main_net, turnover
            FROM fund_flow_daily
            WHERE trade_date = ?
            ORDER BY {col} {order_dir}
            LIMIT ?
        """, [date, limit]).df()
        # 补齐名称
        try:
            names = get_stock_name_map()
            df["name"] = df["symbol"].map(names).fillna("")
        except Exception:
            df["name"] = ""
        return df
    finally:
        conn.close()



# 🔴 必须按「市场 + 前缀」联合判定，不能只看前缀：
# 上证指数系列是 sh 目录下的 000xxx（000001=上证指数、000300=沪深300…），
# 与深市主板个股代码完全同形（000001=平安银行）。只看前缀会把指数当个股入库，
# 造成 46 个代码沪深撞码污染。
_SH_STOCK_PREFIXES = ("600", "601", "603", "605", "688", "689")
_SZ_STOCK_PREFIXES = ("000", "001", "002", "003", "300", "301", "302")
_BJ_STOCK_PREFIXES = ("920",)

# 兼容旧引用
_TARGET_PREFIXES = _SH_STOCK_PREFIXES + _SZ_STOCK_PREFIXES


def is_target_stock(symbol: str, market: str | None = None) -> bool:
    """判断是否为 A 股个股。

    参数:
        symbol: 6 位代码
        market: 市场标识（'sh'/'sz'/'bj'，来自 TDX 文件所在目录）。
                **强烈建议传入**：只有结合市场才能把 sh 目录的 000xxx 上证指数
                与 sz 目录的 000xxx 深市主板个股区分开。

    不传 market 时：按「沪深两市个股前缀」判定（用于过滤已入库代码），
    口径与改动前一致，不含北交所。
    """
    s = str(symbol).strip().zfill(6)
    if market:
        m = str(market).strip().lower()
        if m in ("sh", "sse", "ss"):
            return s.startswith(_SH_STOCK_PREFIXES)
        if m in ("sz", "szse"):
            return s.startswith(_SZ_STOCK_PREFIXES)
        if m in ("bj", "bse"):
            # 北交所暂不纳入，与重构前 _TARGET_PREFIXES 口径一致（沪深两市）。
            # 若要启用：改为 return s.startswith(_BJ_STOCK_PREFIXES)，
            # 并同步确认 screener 选股口径与 backtest/limit.py 的 30% 涨跌停档位。
            return False
        return False
    return s.startswith(_SH_STOCK_PREFIXES) or s.startswith(_SZ_STOCK_PREFIXES)


def delete_non_target_stocks() -> dict:
    """
    删除非目标板块的股票数据（北交所、B股、三板、基金等）。
    仅保留上海主板(60)、深圳主板(00)、创业板(30)、科创板(688)。

    返回: {"deleted_stocks": int, "deleted_rows": int}
    """
    conn = get_connection()
    try:
        r = conn.execute("""
            SELECT COUNT(DISTINCT symbol), COUNT(*)
            FROM daily_kline
            WHERE symbol NOT LIKE '60%'
              AND symbol NOT LIKE '00%'
              AND symbol NOT LIKE '30%'
              AND symbol NOT LIKE '688%'
        """).fetchone()
        deleted_stocks = r[0] if r else 0
        deleted_rows = r[1] if r else 0

        if deleted_rows > 0:
            conn.execute("""
                DELETE FROM daily_kline
                WHERE symbol NOT LIKE '60%'
                  AND symbol NOT LIKE '00%'
                  AND symbol NOT LIKE '30%'
                  AND symbol NOT LIKE '688%'
            """)
        return {"deleted_stocks": deleted_stocks, "deleted_rows": deleted_rows}
    finally:
        conn.close()


def get_board_stats() -> pd.DataFrame:
    """按板块统计数据库内股票数量和数据行数"""
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "daily_kline"):
            return pd.DataFrame()
        return conn.execute("""
            SELECT
                CASE
                    WHEN symbol LIKE '60%' THEN '上海主板'
                    WHEN symbol LIKE '00%' THEN '深主板'
                    WHEN symbol LIKE '30%' THEN '创业板'
                    WHEN symbol LIKE '688%' THEN '科创板'
                    WHEN symbol LIKE '8%' OR symbol LIKE '4%' OR symbol LIKE '9%' THEN '北交所'
                    ELSE '其他'
                END as board,
                COUNT(DISTINCT symbol) as stock_count,
                COUNT(*) as rows
            FROM daily_kline
            GROUP BY board
            ORDER BY stock_count DESC
        """).df()
    finally:
        conn.close()


# ────────────────────────── 查询操作 ──────────────────────────

def _table_exists(conn, table: str) -> bool:
    """检查表是否存在（兼容 read_only 连接）"""
    try:
        r = conn.execute(
            "SELECT COUNT(*) FROM information_schema.tables "
            "WHERE table_schema='main' AND table_name=?", [table]
        ).fetchone()
        return r[0] > 0 if r else False
    except Exception:
        return False


# ────────────────────── 复权（读时实时计算） ──────────────────────

def fetch_adj_factor(symbols: list[str]) -> dict[str, "pd.Series"]:
    """取后复权累积因子 adj：{symbol: Series(index=trade_date, values=adj)}。

    daily_kline 只存原始价；前复权在读取时按当前锚点计算：
        qfq[d] = raw[d] × adj[d] / adj[L]
    因此这里返回的是 adj 本身（单调不减），锚点 L 在缩放时取该股票最新交易日。
    """
    if not symbols:
        return {}
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "adjust_factor"):
            return {}
        out: dict[str, "pd.Series"] = {}
        ph = ",".join(["?"] * len(symbols))
        d = _fetch_df(
            conn,
            f"SELECT symbol, trade_date, factor FROM adjust_factor "
            f"WHERE symbol IN ({ph}) ORDER BY symbol, trade_date",
            list(symbols),
        )
        if d.empty:
            return {}
        d["trade_date"] = pd.to_datetime(d["trade_date"])
        for sym, g in d.groupby("symbol"):
            out[sym] = g.set_index("trade_date")["factor"].sort_index()
        return out
    finally:
        conn.close()


def to_qfq(df: "pd.DataFrame", adj: "pd.Series") -> "pd.DataFrame":
    """把原始价 DataFrame 缩放为前复权价。

    df:  index=trade_date，含 open/high/low/close/volume（amount 不变）
    adj: 该股票的后复权累积因子 Series（index=trade_date）

    前复权价 = 原始价 × adj[d] / adj[L]；
    成交量反向缩放（成交额守恒：qfq价 × qfq量 = 原始价 × 原始量）；
    amount 保持不变。
    """
    if df is None or df.empty or adj is None or len(adj) == 0:
        return df
    # 对齐到 df 的日期（缺失日期向前/向后填充；无因子记录 → 1.0 即原始价）
    a = adj.reindex(df.index.union(adj.index)).ffill().bfill().reindex(df.index)
    a = a.fillna(1.0).astype(float)
    adj_l = float(adj.iloc[-1]) if len(adj) else 1.0
    if adj_l <= 0:
        return df
    r = a / adj_l
    out = df.copy()
    for c in ("open", "high", "low", "close"):
        if c in out.columns:
            out[c] = out[c] * r
    if "volume" in out.columns:
        out["volume"] = out["volume"] / r.replace(0, float("nan"))
    return out


def to_raw(df: "pd.DataFrame", adj: "pd.Series") -> "pd.DataFrame":
    """前复权价 → 原始价（daily_kline 物化前复权后的逆运算）。

    raw[d] = qfq[d] × adj[L] / adj[d]
    """
    if df is None or df.empty or adj is None or len(adj) == 0:
        return df
    a = adj.reindex(df.index.union(adj.index)).ffill().bfill().reindex(df.index)
    a = a.fillna(1.0).astype(float)
    adj_l = float(adj.iloc[-1]) if len(adj) else 1.0
    if adj_l <= 0:
        return df
    r = a / adj_l
    out = df.copy()
    for c in ("open", "high", "low", "close"):
        if c in out.columns:
            out[c] = out[c] / r.replace(0, float("nan"))
    if "volume" in out.columns:
        out["volume"] = out["volume"] * r
    return out


def get_kline(symbol: str, start: str = None, end: str = None,
              source: str = None, adjust: str = "qfq") -> pd.DataFrame:
    """
    从数据库查询单只股票的日线数据。

    ⚠️ daily_kline 中存储的**就是前复权价**（由 data/sync 在写入时物化），
    因此 adjust="qfq"（默认）直接读取即可，无需额外计算。

    参数:
        symbol: 股票代码
        start: 起始日期 "YYYY-MM-DD"（含）
        end:   结束日期 "YYYY-MM-DD"（含）
        source: 数据来源过滤
        adjust: "qfq"（默认，直接返回库内前复权价）
                "raw"（按后复权因子还原为原始价）

    返回:
        DataFrame，index 为 trade_date，列为 [open, high, low, close, volume]
    """
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "daily_kline"):
            return pd.DataFrame()

        where = ["symbol = ?"]
        params = [symbol]
        if start:
            where.append("trade_date >= ?")
            params.append(start)
        if end:
            where.append("trade_date <= ?")
            params.append(end)
        if source:
            where.append("source = ?")
            params.append(source)

        query = f"""
            SELECT trade_date, open, high, low, close, volume
            FROM daily_kline
            WHERE {' AND '.join(where)}
            ORDER BY trade_date
        """
        df = _fetch_df(conn, query, params)
        if df.empty:
            return pd.DataFrame()
        df["trade_date"] = pd.to_datetime(df["trade_date"])
        df = df.set_index("trade_date")
        if adjust == "raw":
            df = to_raw(df, fetch_adj_factor([symbol]).get(symbol))
        return df
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════
# 基准指数日线（index_daily，独立表）
# ══════════════════════════════════════════════════════════════════

def insert_index_kline(symbol: str, df: pd.DataFrame, source: str = "akshare_index") -> int:
    """将指数日线 upsert 进 index_daily 表。

    df: index 为 date，含 open/high/low/close/volume（amount 可选，NULL 填充）。
    返回写入行数。
    """
    if df is None or df.empty:
        return 0
    conn = get_connection()
    try:
        _ensure_tables(conn)
        write_df = df.copy()
        if write_df.index.name is not None:
            write_df = write_df.rename_axis(None)
        base_cols = ["open", "high", "low", "close", "volume"]
        w = write_df[[c for c in base_cols if c in write_df.columns]].copy()
        if "amount" not in write_df.columns:
            w["amount"] = None
        w["symbol"] = symbol
        w["source"] = source
        w["trade_date"] = w.index
        w["updated_at"] = datetime.now()
        conn.execute("BEGIN")
        try:
            conn.execute("INSERT OR REPLACE INTO index_daily BY NAME SELECT * FROM w")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return len(w)
    finally:
        conn.close()


def get_index_kline(symbol: str, start: str = None, end: str = None) -> pd.DataFrame:
    """从 index_daily 读取基准指数日线。

    返回形状与 get_kline 一致：index 为 trade_date（DatetimeIndex 升序），
    列为 [open, high, low, close, volume]。下游 compute_benchmark_metrics 与
    signal_tracker._series_fwd_return 只用 close 列，但形状须对齐以便替换 get_kline。

    ⚠️ 用 trim(symbol)=? 而非 symbol=?：规避 filter_pushdown 把等值查下推成
    整块跳过导致静默丢行（同 daily_kline，任务 #40/#47）。
    """
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "index_daily"):
            return pd.DataFrame()
        where = ["trim(symbol) = ?"]
        params = [symbol]
        if start:
            where.append("trade_date >= ?")
            params.append(start)
        if end:
            where.append("trade_date <= ?")
            params.append(end)
        query = """
            SELECT trade_date, open, high, low, close, volume
            FROM index_daily
            WHERE {where}
            ORDER BY trade_date
        """.format(where=" AND ".join(where))
        df = _fetch_df(conn, query, params)
        if df is None or df.empty:
            return pd.DataFrame()
        df["trade_date"] = pd.to_datetime(df["trade_date"])
        df = df.set_index("trade_date")
        return df.sort_index()
    finally:
        conn.close()


def get_index_latest_date(symbol: str = None) -> str | None:
    """index_daily 最新交易日；指定 symbol 则返回该 symbol 的最新日（'YYYY-MM-DD'）。"""
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "index_daily"):
            return None
        if symbol:
            r = conn.execute(
                "SELECT MAX(trade_date) FROM index_daily WHERE trim(symbol) = ?", [symbol]
            ).fetchone()
        else:
            r = conn.execute("SELECT MAX(trade_date) FROM index_daily").fetchone()
        return str(r[0]) if r and r[0] else None
    finally:
        conn.close()


def get_kline_batch(symbols: list[str], start: str = None,
                    end: str = None, adjust: str = "qfq") -> dict[str, pd.DataFrame]:
    """
    批量查询多只股票的日线数据（库内即为前复权价）。

    返回:
        {"600036": DataFrame, "000001": DataFrame, ...}
    """
    if not symbols:
        return {}

    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "daily_kline"):
            return {}
        placeholders = ",".join(["?"] * len(symbols))
        where = [f"symbol IN ({placeholders})"]
        params = list(symbols)
        if start:
            where.append("trade_date >= ?")
            params.append(start)
        if end:
            where.append("trade_date <= ?")
            params.append(end)

        query = f"""
            SELECT symbol, trade_date, open, high, low, close, volume
            FROM daily_kline
            WHERE {' AND '.join(where)}
            ORDER BY symbol, trade_date
        """
        df = conn.execute(query, params).df()
        if df.empty:
            return {}

        df["trade_date"] = pd.to_datetime(df["trade_date"])

        adj_map = fetch_adj_factor(list(symbols)) if adjust == "raw" else {}
        result = {}
        for sym, group in df.groupby("symbol"):
            g = group.set_index("trade_date")[["open", "high", "low", "close", "volume"]]
            g = g.sort_index()
            if adjust == "raw":
                g = to_raw(g, adj_map.get(sym))
            result[sym] = g
        return result
    finally:
        conn.close()


def search_kline(symbols: list[str], start: str, end: str,
                 fields: list[str] = None, adjust: str = "qfq") -> pd.DataFrame:
    """
    灵活查询接口：返回指定股票的指定字段，适合分析型查询（默认**前复权**）。

    参数:
        symbols: 股票代码列表
        start/end: 日期范围
        fields: 需要的列，默认全部。支持: symbol, trade_date, open, high, low, close, volume
        adjust: "qfq"（默认）/ "raw"

    返回:
        DataFrame（不设 index，方便 join/groupby）
    """
    if not symbols:
        return pd.DataFrame()

    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "daily_kline"):
            return pd.DataFrame()
        if fields:
            cols = ", ".join(f for f in fields if f in
                             ["symbol", "trade_date", "open", "high", "low", "close", "volume"])
        else:
            cols = "symbol, trade_date, open, high, low, close, volume"

        placeholders = ",".join(["?"] * len(symbols))
        query = f"""
            SELECT {cols}
            FROM daily_kline
            WHERE symbol IN ({placeholders})
              AND trade_date >= ?
              AND trade_date <= ?
            ORDER BY symbol, trade_date
        """
        df = _fetch_df(conn, query, list(symbols) + [start, end])
        if df.empty:
            return df
        if "trade_date" in df.columns:
            df["trade_date"] = pd.to_datetime(df["trade_date"])

        if adjust == "raw" and "symbol" in df.columns:
            adj_map = fetch_adj_factor(list(symbols))
            parts = []
            for sym, g in df.groupby("symbol", sort=False):
                parts.append(to_raw(g.set_index("trade_date"), adj_map.get(sym)).reset_index())
            df = pd.concat(parts, ignore_index=True)
        return df
    finally:
        conn.close()


# ────────────────────────── 元数据查询 ──────────────────────────

def get_db_stats() -> dict:
    """获取数据库统计信息"""
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "daily_kline"):
            return {
                "stock_count": 0, "total_rows": 0,
                "min_date": None, "max_date": None,
                "sources": [], "db_size_mb": 0,
            }
        stats = {}

        # 股票数量
        r = conn.execute("SELECT COUNT(DISTINCT symbol) FROM daily_kline").fetchone()
        stats["stock_count"] = r[0] if r else 0

        # 总数据行数
        r = conn.execute("SELECT COUNT(*) FROM daily_kline").fetchone()
        stats["total_rows"] = r[0] if r else 0

        # 日期范围
        r = conn.execute(
            "SELECT MIN(trade_date), MAX(trade_date) FROM daily_kline"
        ).fetchone()
        stats["min_date"] = str(r[0]) if r and r[0] else None
        stats["max_date"] = str(r[1]) if r and r[1] else None

        # 数据源分布
        r = conn.execute(
            "SELECT source, COUNT(*) as cnt FROM daily_kline GROUP BY source ORDER BY cnt DESC"
        ).fetchall()
        stats["sources"] = [{"source": row[0], "count": row[1]} for row in r]

        # 数据库文件大小
        if DB_PATH.exists():
            stats["db_size_mb"] = round(DB_PATH.stat().st_size / (1024 * 1024), 2)
        else:
            stats["db_size_mb"] = 0

        return stats
    finally:
        conn.close()


def get_stocks_in_db() -> pd.DataFrame:
    """获取数据库中已有的股票列表及其数据范围"""
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "daily_kline"):
            return pd.DataFrame()
        query = """
            SELECT
                k.symbol,
                COALESCE(s.name, '') as name,
                COALESCE(s.market, '') as market,
                MIN(k.trade_date) as data_start,
                MAX(k.trade_date) as data_end,
                COUNT(*) as rows
            FROM daily_kline k
            LEFT JOIN stock_info s ON k.symbol = s.symbol
            GROUP BY k.symbol, s.name, s.market
            ORDER BY k.symbol
        """
        df = _fetch_df(conn, query)
        if not df.empty:
            for col in ["data_start", "data_end"]:
                df[col] = pd.to_datetime(df[col])
        return df
    finally:
        conn.close()


# ────────────────────────── 分析辅助 ──────────────────────────

# 高频只读查询的进程内 TTL 缓存：
# 这些函数每次渲染页面都会被调用（如资金排名页），内部是整表扫描/大 JOIN，
# 用 300s 短缓存避免重复全表查询。数据同步后调用 invalidate_cache() 显式失效。
_TTL_CACHE: dict[str, tuple[float, object]] = {}
_CACHE_TTL = 300  # 秒


def invalidate_cache(*keys: str) -> None:
    """清除分析缓存；不带参数时清除全部（数据同步成功后调用）"""
    if not keys:
        _TTL_CACHE.clear()
    else:
        for k in keys:
            _TTL_CACHE.pop(k, None)


def _cached(key: str, ttl: int, fn):
    hit = _TTL_CACHE.get(key)
    if hit and _time.monotonic() - hit[0] < ttl:
        return hit[1]
    val = fn()
    _TTL_CACHE[key] = (_time.monotonic(), val)
    return val


def get_latest_trading_date() -> str | None:
    """获取数据库中最新的交易日期，返回 'YYYY-MM-DD'"""
    return _cached("latest_trading_date", _CACHE_TTL, _latest_trading_date_db)


def _latest_trading_date_db() -> str | None:
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "daily_kline"):
            return None
        r = conn.execute("SELECT MAX(trade_date) FROM daily_kline").fetchone()
        return str(r[0]) if r and r[0] else None
    finally:
        conn.close()


def get_common_trading_date() -> str | None:
    """返回 daily_kline 和 fund_flow_daily 两个表都有数据的最近日期。

    用于资金排名等需要两个数据源对齐的场景。
    如果任一表为空或没有交集日期，返回 None。
    结果带 TTL 缓存，数据同步后调用 invalidate_cache() 失效。
    """
    return _cached("common_trading_date", _CACHE_TTL, _common_trading_date_db)


def _common_trading_date_db() -> str | None:
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "daily_kline") or not _table_exists(conn, "fund_flow_daily"):
            return None
        r = conn.execute("""
            SELECT k.trade_date
            FROM daily_kline k
            INNER JOIN fund_flow_daily f ON f.trade_date = k.trade_date
            GROUP BY k.trade_date
            ORDER BY k.trade_date DESC
            LIMIT 1
        """).fetchone()
        return str(r[0]) if r and r[0] else None
    finally:
        conn.close()


def today_or_latest_trading_day() -> str:
    """
    返回今天或最近交易日。

    规则：仅当「今天」在 daily_kline 中已有数据时才返回今天，
    否则返回数据库中最近的交易日。天然覆盖三种情况：
      - 周末（周六/周日）
      - 法定节假日（春节、国庆等，即使落在工作日）
      - 交易日开盘前尚未完成同步
    数据库为空时退回上周五。
    """
    from datetime import date, timedelta
    today = date.today()
    today_str = today.strftime("%Y-%m-%d")

    latest_db = get_latest_trading_date()
    if latest_db:
        return today_str if latest_db == today_str else latest_db

    # 数据库为空时退回上周五
    weekday = today.weekday()
    days_since_friday = weekday - 4  # Sat=5→1, Sun=6→2
    last_friday = today - timedelta(days=days_since_friday)
    return last_friday.strftime("%Y-%m-%d")


def get_latest_date_for_stock(symbol: str) -> str | None:
    """获取单只股票在数据库中的最新交易日期，返回 'YYYY-MM-DD'

    与 get_latest_trading_date() 的区别：该函数只查指定 symbol，
    用于增量同步时按每只股票各自的最新日期判断是否需要导入。
    """
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "daily_kline"):
            return None
        r = conn.execute(
            "SELECT MAX(trade_date) FROM daily_kline WHERE symbol = ?", [symbol]
        ).fetchone()
        return str(r[0]) if r and r[0] else None
    finally:
        conn.close()


def get_all_latest_dates() -> dict[str, str]:
    """批量获取所有股票的最新交易日期，返回 {symbol: 'YYYY-MM-DD'}

    一次 SQL 查询替代数千次单股查询，用于增量同步时内存过滤。
    """
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "daily_kline"):
            return {}
        df = conn.execute(
            "SELECT symbol, MAX(trade_date) AS latest FROM daily_kline GROUP BY symbol"
        ).fetchdf()
        return {
            row["symbol"]: str(row["latest"])
            for _, row in df.iterrows()
            if row["latest"] is not None
        }
    finally:
        conn.close()


def get_trading_date_range(n_back: int) -> tuple[str, str] | tuple[None, None]:
    """
    获取最近 N 个交易日的起止日期。

    参数:
        n_back: 往回取多少个交易日

    返回:
        (start_date, end_date) 或 (None, None)
    """
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "daily_kline"):
            return None, None
        r = conn.execute("""
            WITH dates AS (
                SELECT DISTINCT trade_date
                FROM daily_kline
                ORDER BY trade_date DESC
                LIMIT ?
            )
            SELECT MIN(trade_date), MAX(trade_date) FROM dates
        """, [n_back]).fetchone()
        if r and r[0]:
            return str(r[0]), str(r[1])
        return None, None
    finally:
        conn.close()


def get_all_symbols() -> list[str]:
    """获取数据库中所有股票代码列表"""
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "daily_kline"):
            return []
        r = conn.execute(
            "SELECT DISTINCT symbol FROM daily_kline ORDER BY symbol"
        ).fetchall()
        return [row[0] for row in r]
    finally:
        conn.close()


def get_stock_name_map() -> dict[str, str]:
    """获取数据库中所有有名称的股票代码→名称映射。

    **stock_info 为主、screener 本地缓存补缺**（合并，不是二选一）——
    详见 :func:`_stock_name_map_db` 里 2026-12-12 的缺陷说明：旧实现「表里只要有
    任意一行带名字就 return」，导致新股（如 688825 长鑫科技）永远显示空名。

    结果带 TTL 缓存，数据同步后调用 invalidate_cache() 失效。"""
    return _cached("stock_name_map", _CACHE_TTL, _stock_name_map_db)


def _name_index() -> dict[str, list[str]]:
    """构建 名称→[代码] 索引（小写、去空格），带 TTL 缓存避免每次击键全量重建。"""
    return _cached("name_index", _CACHE_TTL, _build_name_index)


def _build_name_index() -> dict[str, list[str]]:
    name_map = get_stock_name_map()
    idx: dict[str, list[str]] = {}
    for code, name in name_map.items():
        key = str(name).lower().replace(" ", "")
        if not key:
            continue
        idx.setdefault(key, [])
        if code not in idx[key]:
            idx[key].append(code)
    return idx


def search_stocks(raw: str, limit: int = 20) -> list[dict]:
    """按代码或名称模糊搜索，返回 [{code,name}, ...]（无 st 依赖，供侧边栏/全局搜索）。

    规则：6 位纯数字 → 精确代码；其它 → 名称精确/子串/含字匹配。
    """
    raw = (raw or "").strip()
    if not raw:
        return []
    name_map = get_stock_name_map()
    idx = _name_index()

    if raw.isdigit() and len(raw) == 6:
        code = raw.zfill(6)
        return [{"code": code, "name": name_map.get(code, "")}] if code in name_map else []

    lowered = raw.lower().replace(" ", "")
    seen, out = set(), []
    for name_key, codes in sorted(idx.items(), key=lambda kv: (len(kv[0]), kv[0])):
        if lowered in name_key:
            for c in codes:
                if c not in seen:
                    seen.add(c)
                    out.append({"code": c, "name": name_map.get(c, "")})
    if out:
        return out[:limit]

    # 名称含任意输入字（反向部分匹配）
    for name_key, codes in idx.items():
        if any(ch in name_key for ch in lowered):
            for c in codes:
                if c not in seen:
                    seen.add(c)
                    out.append({"code": c, "name": name_map.get(c, "")})
    return out[:limit]


def resolve_code(raw: str) -> str | None:
    """智能解析用户输入为单个 6 位代码（无 st 依赖）。6位数字→代码；否则名称模糊取第一个。"""
    matches = search_stocks(raw, limit=10)
    return matches[0]["code"] if matches else None


def _stock_name_map_db() -> dict[str, str]:
    """代码→名称映射：**stock_info 为主，screener 本地缓存补缺**（合并，不是二选一）。

    ## 🔴 为什么必须合并（2026-12-12 缺陷）
    旧实现是「二选一」：``stock_info`` 里**只要有任意一行**带名字就直接 return，
    回退到 screener 的分支**永远走不到**。于是任何 ``stock_info`` 里缺名字的股票
    （新股、或 ``industry_db`` 只写了 industry 的行）在 UI 上永远显示空名 ——
    实测 688825（长鑫科技，科创板新股）诊断表名称列空白，而 screener 缓存里
    明明有它的名字。**表越满，回退越不可能生效**，属静默失真。

    ## 两种缺失都要覆盖
    * **整行不存在**（新股尚未进 stock_info）→ 靠 screener 补；
    * **有行但 name 为空**（``industry_db.py:45`` 只写 symbol/industry，
      从不写 name）→ 同样靠 screener 补。
    两者对下游完全等价（都表现为「查不到名字」），故统一用「stock_info 没有有效名
    就用 screener 补」一条规则覆盖。

    ## 🔴 优先级：stock_info 覆盖 screener
    反向（screener 覆盖 stock_info）会引入回归风险：stock_info 的名字是历史沉淀，
    而 screener 是实时快照，两者对 ST/更名个股可能不一致。**只补缺、不覆盖**，
    保证已有行为逐字不变。

    ## 🔴 绝不触发网络
    ``get_stock_list()`` 在缓存过期时会**抓全市场行情**（``_fetch_spot_data``，
    多页 HTTP）。本函数是每次页面渲染都调的热点路径（外层还有 300s TTL 缓存），
    绝不能让它退化成网络调用 ⇒ **只读本地 CSV 缓存文件**，缓存不存在就跳过补缺，
    宁可少补几只，也不得阻塞 UI 或在离线环境抛异常。
    """
    out: dict[str, str] = {}

    conn = get_connection(read_only=True)
    try:
        if _table_exists(conn, "stock_info"):
            # 🔴 不过滤 name：先全量取回，下面按「有效名」判定，两种缺失一并处理。
            for sym, name in conn.execute(
                "SELECT symbol, name FROM stock_info").fetchall():
                if not sym:
                    continue
                key = str(sym).strip().zfill(6)
                nm = "" if name is None else str(name).strip()
                if nm:                       # 只有有效名才占位，空名留给 screener 补
                    out[key] = nm
    finally:
        conn.close()

    # 补缺：只读本地 screener 缓存，**不调用 get_stock_list()**（它会联网）。
    try:
        from .screener import _CACHE_FILE
        if _CACHE_FILE.exists():
            import csv
            with open(_CACHE_FILE, "r", encoding="utf-8", newline="") as f:
                for row in csv.DictReader(f):
                    code = (row.get("code") or "").strip().zfill(6)
                    name = (row.get("name") or "").strip()
                    # 只补缺：stock_info 已有有效名的绝不覆盖
                    if code and name and code not in out:
                        out[code] = name
    except Exception:  # noqa: BLE001 - 补缺是锦上添花，失败不得影响主路径
        pass

    return out


# ══════════════════════════════════════════
# 自选股 CRUD
# ══════════════════════════════════════════

def add_to_watchlist(symbol: str, name: str = "", note: str = "") -> bool:
    """添加/更新自选股"""
    conn = get_connection(read_only=False)
    try:
        conn.execute("""
            INSERT OR REPLACE INTO watchlist (symbol, name, note)
            VALUES (?, ?, ?)
        """, [str(symbol).strip().zfill(6), name, note])
        return True
    except Exception:
        return False
    finally:
        conn.close()


def remove_from_watchlist(symbol: str) -> bool:
    """从自选股移除"""
    conn = get_connection(read_only=False)
    try:
        conn.execute("DELETE FROM watchlist WHERE symbol = ?",
                     [str(symbol).strip().zfill(6)])
        return True
    except Exception:
        return False
    finally:
        conn.close()


def get_watchlist() -> pd.DataFrame:
    """获取全部自选股"""
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "watchlist"):
            return pd.DataFrame(columns=["symbol", "name", "added_at", "note"])
        return conn.execute(
            "SELECT symbol, name, added_at, note FROM watchlist ORDER BY added_at DESC"
        ).df()
    finally:
        conn.close()


def compute_daily_returns(symbols: list[str], start: str, end: str) -> pd.DataFrame:
    """
    计算多只股票的日收益率矩阵（收盘价 pct_change）。

    返回:
        DataFrame，index=date, columns=symbol, values=daily_return
    """
    df = search_kline(symbols, start, end, fields=["symbol", "trade_date", "close"])
    if df.empty:
        return pd.DataFrame()

    pivot = df.pivot(index="trade_date", columns="symbol", values="close")
    pivot = pivot.sort_index()
    returns = pivot.pct_change().dropna(how="all")
    return returns


def compute_correlation(symbols: list[str], start: str, end: str) -> pd.DataFrame:
    """
    计算多只股票的相关性矩阵。

    返回:
        DataFrame，index=symbol, columns=symbol, values=correlation
    """
    returns = compute_daily_returns(symbols, start, end)
    if returns.empty or len(returns) < 10:
        return pd.DataFrame()
    return returns.corr()


# ══════════════════════════════════════════════════════════════════
# 数据策略统一：新增表的 CRUD 函数
# ══════════════════════════════════════════════════════════════════

# ── M5-D 第二批：写库正确性基础设施 ──
#
# 故障背景（2026-09-28 实测）：industry_spot / industry_stocks / financial_data /
# zt_pool_daily / lhb_daily / stock_profitability / stock_news 七张表长期 0 行。
# 根因**不是**「上游没数据」，而是 insert_* 两类写库缺陷被调用方 `except: pass` 吞掉：
#   ① 按位置写入 `INSERT INTO <t> SELECT * FROM write_df`：只要 write_df 的列数/顺序
#      与建表 DDL 不一致（少列 / 多列 / 换名），DuckDB 抛 BinderException；
#   ② 上游用 `code` / `date` / `profit_growth` 等**非标准列名**，导致 NOT NULL 列
#      （symbol / trade_date / report_period…）缺席 → ConstraintException。
# 对策：统一走「显式列名 INSERT」+「NOT NULL 列强校验」，并在写入前把上游键列
# 归一为标准名（symbol / name）。

# 上游「代码 / 名称」类列名 → 表标准列名（逐列实测确定，勿臆造）。
_KEY_COL_ALIASES: dict[str, str] = {
    "code": "symbol",
    "代码": "symbol",
    "股票代码": "symbol",
    "stock_code": "symbol",
    "ts_code": "symbol",
    "名称": "name",
    "股票简称": "name",
    "stock_name": "name",
}


def _rename_to_standard_keys(df: pd.DataFrame) -> pd.DataFrame:
    """把上游「代码/名称」类列重命名为标准 ``symbol`` / ``name``。

    仅在目标列尚不存在时重命名，且一个目标列只取首个命中的别名，避免覆盖调用方
    已提供的标准列。无匹配时原样返回（不做多余拷贝）。
    """
    rename: dict[str, str] = {}
    for src, dst in _KEY_COL_ALIASES.items():
        if src in df.columns and dst not in df.columns and dst not in rename.values():
            rename[src] = dst
    return df.rename(columns=rename) if rename else df


def _assert_key_not_null(df: pd.DataFrame, cols: tuple[str, ...], where: str) -> None:
    """校验必需键列存在且非空；否则抛显式异常（不让非法数据抵达 DuckDB）。"""
    missing = [c for c in cols if c not in df.columns]
    if missing:
        raise ValueError(f"{where}: 缺少必需列 {missing}（现有列={list(df.columns)}）")
    for c in cols:
        if df[c].isna().any():
            raise ValueError(f"{where}: 必需列 {c} 含空值，拒绝写入")


def _to_iso_date(value) -> str:
    """把 ``'YYYYMMDD'`` / ``'YYYY-MM-DD'`` / ``date`` / ``datetime`` 归一为 ISO ``'YYYY-MM-DD'``。

    DuckDB 的 DATE 列与 ``'20260928'`` 这类非 ISO 字符串直接比较会被拒
    （``ConversionException: expected format is (YYYY-MM-DD)``），读/删前必须归一。
    """
    return pd.to_datetime(str(value)).strftime("%Y-%m-%d")


def _explicit_insert(conn, table: str, df: pd.DataFrame,
                     notnull_cols: tuple[str, ...]) -> int:
    """把 ``df`` 按**显式列名**写入 ``table``（消除「按位置 INSERT」的列序耦合）。

    * ``insert_cols`` = ``df`` 的列 ∩ ``table`` 的真实列（从 DDL 实时读取）；
    * 强校验 ``notnull_cols`` 必须全部落在 ``insert_cols`` 内且不含空值，否则**提前
      raise**（不让非法数据抵达 DuckDB 再抛 ConstraintException）；
    * ``updated_at`` 等有默认值的列不写，由 ``DEFAULT CURRENT_TIMESTAMP`` 填充。

    返回写入行数。
    """
    table_cols = [d[0] for d in conn.execute(f"SELECT * FROM {table} LIMIT 0").description]
    insert_cols = [c for c in df.columns if c in table_cols]
    missing = [c for c in notnull_cols if c not in insert_cols]
    if missing:
        raise ValueError(
            f"{table}: 写入列缺少 NOT NULL 列 {missing}；"
            f"可写列={insert_cols}，表列={table_cols}"
        )
    for c in notnull_cols:
        if df[c].isna().any():
            raise ValueError(f"{table}: NOT NULL 列 {c} 含空值，拒绝写入")
    col_list = ", ".join(insert_cols)
    conn.register("write_df", df)
    try:
        conn.execute(f"INSERT INTO {table} ({col_list}) SELECT {col_list} FROM write_df")
    finally:
        conn.unregister("write_df")
    return len(df)


def _upsert_by_key(conn, table: str, df: pd.DataFrame,
                   notnull_cols: tuple[str, ...],
                   conflict_cols: str | tuple[str, ...]) -> int:
    """按 ``conflict_cols`` upsert：**只覆盖本次 df 提供的列**，未提供的列保留原值。

    用于「多个上游源先后写同一批键」的场景（如 ``industry_spot`` 的 summary 源 +
    fund_flow 源）。整体 ``DELETE``+``INSERT`` 会让后写者清空先写者独有列；upsert 只更新
    本次带来的列，从而两源互补。

    ``conflict_cols`` 支持单列（``"ledger_id"``）或多列复合
    （``("name", "snapshot_date")``）；必须与目标表上真实的 PRIMARY KEY / UNIQUE 约束
    **完全一致**，否则 DuckDB 报 "does not have a primary key or unique constraint on
    the specified columns"。
    """
    if isinstance(conflict_cols, str):
        conflict_cols = (conflict_cols,)
    table_cols = [d[0] for d in conn.execute(f"SELECT * FROM {table} LIMIT 0").description]
    insert_cols = [c for c in df.columns if c in table_cols]
    missing = [c for c in notnull_cols if c not in insert_cols]
    if missing:
        raise ValueError(f"{table}: 写入列缺少 NOT NULL 列 {missing}；可写列={insert_cols}")
    for c in notnull_cols:
        if df[c].isna().any():
            raise ValueError(f"{table}: NOT NULL 列 {c} 含空值，拒绝写入")
    absent = [c for c in conflict_cols if c not in insert_cols]
    if absent:
        raise ValueError(f"{table}: 冲突列 {absent} 不在写入列内（可写列={insert_cols}）")
    col_list = ", ".join(insert_cols)
    set_cols = [c for c in insert_cols if c not in conflict_cols]
    on_conflict = (f"DO UPDATE SET {', '.join(f'{c} = EXCLUDED.{c}' for c in set_cols)}"
                   if set_cols else "DO NOTHING")
    sql = (f"INSERT INTO {table} ({col_list}) SELECT {col_list} FROM write_df "
           f"ON CONFLICT ({', '.join(conflict_cols)}) {on_conflict}")
    conn.register("write_df", df)
    try:
        conn.execute(sql)
    finally:
        conn.unregister("write_df")
    return len(df)


# ── 行业实时行情上游列名映射（两套真实数据源，逐列实测）──
_INDUSTRY_SPOT_COL_MAP: dict[str, str] = {
    # ak.stock_board_industry_summary_ths()
    "板块": "name",
    "涨跌幅": "pct_change",
    "净流入": "fund_flow",
    "总成交额": "turnover",
    "上涨家数": "up_count",
    "下跌家数": "down_count",
    # ak.stock_fund_flow_industry(symbol="即时")
    "行业": "name",
    "行业-涨跌幅": "pct_change",
    "净额": "fund_flow",
    # 已标准列（幂等；防上游改回英文列名时被丢）
    "name": "name",
    "pct_change": "pct_change",
    "fund_flow": "fund_flow",
    "turnover": "turnover",
    "up_count": "up_count",
    "down_count": "down_count",
}

# ── 财务指标上游列名 → financial_data 表列（逐列实测）──
_FINANCIAL_COL_MAP: dict[str, str] = {
    "symbol": "symbol",
    "report_period": "report_period",
    "roe": "roe",
    "roa": "roa",
    "gross_margin": "gross_margin",
    "net_margin": "net_margin",
    "revenue_yoy": "revenue_yoy",
    "profit_yoy": "profit_yoy",
    "debt_ratio": "debt_ratio",
    "eps": "eps",
    "bps": "bps",
    "current_ratio": "current_ratio",
    "quick_ratio": "quick_ratio",
    "total_revenue": "revenue",      # 上游「营业总收入」→ 表 revenue
    "total_assets": "total_assets",
    "net_profit": "net_profit",
    "announce_date": "announce_date",   # 财报实际披露日（PIT），未知为 NULL
}


# ── 行业板块实时行情 ──

def insert_industry_spot(df: pd.DataFrame, snapshot_date: str) -> int:
    """将行业实时行情写入 DB（按 ``(name, snapshot_date)`` upsert，两源互补、逐日留档）。

    上游两套真实列名（逐列实测）：
      * ``ak.stock_board_industry_summary_ths()``（90 行）：板块/涨跌幅/总成交额/净流入/上涨家数/下跌家数
      * ``ak.stock_fund_flow_industry(symbol="即时")``（90 行）：行业/行业-涨跌幅/净额

    两源行业名集合实测**完全一致**（90∩90，无并集扩张），二者先后写同一批键。
    故用 ``ON CONFLICT(name, snapshot_date) DO UPDATE`` 只覆盖本次 df 提供的列：summary 源的
    turnover/up_count/down_count 不会被随后的 fund_flow 源清空（反之 fund_flow 亦然）。

    🔴 2026-10-15 修复：冲突键由单列 ``name`` 改为复合 ``(name, snapshot_date)``。
    旧主键下同行业的新快照会**覆盖**旧快照（``snapshot_date`` 也在 DO UPDATE 里被改写）
    ⇒ 整表永远只有一天的数据、行业快照**没有历史**。现按日留档，表 PK 同步迁移（
    见 ``_migrate_industry_spot_pk``）。
    """
    conn = get_connection(read_only=False)
    try:
        _ensure_tables(conn)
        df = df.copy()
        df = df.rename(
            columns={k: v for k, v in _INDUSTRY_SPOT_COL_MAP.items() if k in df.columns}
        )
        df = df.loc[:, ~df.columns.duplicated()]
        df["snapshot_date"] = snapshot_date
        df = df[[c for c in ("name", "pct_change", "fund_flow", "turnover",
                             "up_count", "down_count", "snapshot_date") if c in df.columns]]
        df = df.drop_duplicates(subset="name", keep="last")
        _assert_key_not_null(df, ("name",), "insert_industry_spot")
        return _upsert_by_key(conn, "industry_spot", df,
                              ("name", "snapshot_date"),
                              conflict_cols=("name", "snapshot_date"))
    finally:
        conn.close()


def get_industry_spot(snapshot_date: str = None) -> pd.DataFrame:
    """从 DB 读取行业实时行情"""
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "industry_spot"):
            return pd.DataFrame()
        if snapshot_date:
            return conn.execute(
                "SELECT * FROM industry_spot WHERE snapshot_date = ? ORDER BY pct_change DESC",
                [snapshot_date]
            ).df()
        return conn.execute(
            "SELECT * FROM industry_spot WHERE snapshot_date = (SELECT MAX(snapshot_date) FROM industry_spot) ORDER BY pct_change DESC"
        ).df()
    finally:
        conn.close()


def get_industry_spot_latest_date() -> str | None:
    """获取行业行情最新快照日期"""
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "industry_spot"):
            return None
        r = conn.execute("SELECT MAX(snapshot_date) FROM industry_spot").fetchone()
        return str(r[0]) if r and r[0] else None
    finally:
        conn.close()


# ── 行业成分股 ──

def insert_industry_stocks(industry_name: str, stocks: list[dict]) -> int:
    """写入某行业成分股列表到 DB（先删同行业再写）。

    上游 records 键为 ``code`` / ``name``（见 ``industry.fetch_industry_stocks``）。
    """
    conn = get_connection(read_only=False)
    try:
        _ensure_tables(conn)
        df = pd.DataFrame(stocks)
        if df.empty:
            return 0
        df = _rename_to_standard_keys(df)          # code → symbol
        df["industry_name"] = industry_name
        if "stock_name" not in df.columns and "name" in df.columns:
            df["stock_name"] = df["name"].astype(str)
        df = df[[c for c in ("industry_name", "symbol", "stock_name") if c in df.columns]]
        _assert_key_not_null(df, ("industry_name", "symbol"), "insert_industry_stocks")
        conn.execute("DELETE FROM industry_stocks WHERE industry_name = ?", [industry_name])
        return _explicit_insert(conn, "industry_stocks", df, ("industry_name", "symbol"))
    finally:
        conn.close()


def get_industry_stocks_db(industry_name: str = None) -> pd.DataFrame:
    """从 DB 读取行业成分股。industry_name=None 返回全部行业列表"""
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "industry_stocks"):
            return pd.DataFrame()
        if industry_name:
            return conn.execute(
                "SELECT symbol, stock_name, industry_name FROM industry_stocks WHERE industry_name = ?",
                [industry_name]
            ).df()
        return conn.execute(
            "SELECT DISTINCT industry_name FROM industry_stocks ORDER BY industry_name"
        ).df()
    finally:
        conn.close()


def is_industry_stocks_cached(industry_name: str) -> bool:
    """判断某个行业的成分股是否已缓存"""
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "industry_stocks"):
            return False
        r = conn.execute(
            "SELECT COUNT(*) FROM industry_stocks WHERE industry_name = ?", [industry_name]
        ).fetchone()
        return r[0] > 0 if r else False
    finally:
        conn.close()


# ── 行业分类 PIT（时点还原，专治「行业前视」）──

def insert_industry_class_pit(df: pd.DataFrame) -> int:
    """全量替换写入行业分类 PIT 表 ``industry_class_pit``（幂等）。

    * **全量替换语义**：先 ``DELETE FROM industry_class_pit`` 再写；重复调用结果一致。
    * ``symbol`` 归一为 6 位零填充字符串（``astype(str).str.strip().str.zfill(6)``）；
      ``start_date`` / ``update_time`` 归一为可写 datetime（``pd.to_datetime``）。
    * 空 ``df`` → 直接返回 0（**不**删已有数据、不报错）。
    * 按**显式列名**写入（``_explicit_insert``），杜绝「按位置 INSERT」的列序耦合。

    期望 ``df`` 列：``symbol`` / ``start_date`` / ``industry_code`` / ``industry_name`` /
    ``update_time``（额外列会被 ``_explicit_insert`` 按表列过滤掉）。
    """
    conn = get_connection(read_only=False)
    try:
        _ensure_tables(conn)
        if df is None or df.empty:
            return 0
        df = df.copy()
        if "symbol" in df.columns:
            df["symbol"] = df["symbol"].astype(str).str.strip().str.zfill(6)
        for _col in ("start_date", "update_time"):
            if _col in df.columns:
                df[_col] = pd.to_datetime(df[_col])
        keep = [c for c in ("symbol", "start_date", "industry_code",
                            "industry_name", "update_time") if c in df.columns]
        df = df[keep]
        conn.execute("DELETE FROM industry_class_pit")
        return _explicit_insert(conn, "industry_class_pit", df, ("symbol", "start_date"))
    finally:
        conn.close()


def get_industry_stocks_asof(industry_name: str, as_of: str) -> list[str]:
    """返回在 ``as_of`` 当日属于一级行业 ``industry_name`` 的全部 ``symbol``（时点还原，PIT）。

    语义：对每个 ``symbol`` 取 ``start_date <= as_of`` 中 ``start_date`` **最大**的那条分类
    记录（即 ``as_of`` 时点最近一次生效的分类），仅当该记录的 ``industry_name`` **精确等于**
    参数时才命中；从未在 ``as_of`` 前出现分类的 symbol 不返回。

    🔴 与 legacy 分支的关键差异：本函数用**精确等值匹配**（``=``），而
    ``data/industry_db.py::get_industry_stocks_from_db`` 走 ``industry LIKE '%name%'``。
    原因：``industry_name`` 是从申万代码派生出的**一级行业名**，模糊匹配会把「电子」误命中
    「电子服务」等相邻/二级行业名，串行业；PIT 还原必须口径唯一、逐字一致，故此处必须等值。

    表不存在 / 无数据 → 返回 ``[]``（不抛异常）。
    """
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "industry_class_pit"):
            return []
        as_of_iso = _to_iso_date(as_of)
        rows = conn.execute(
            """
            WITH ranked AS (
                SELECT symbol,
                       industry_name,
                       ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY start_date DESC) AS rn
                FROM industry_class_pit
                WHERE start_date <= ?
            )
            SELECT symbol FROM ranked
            WHERE rn = 1 AND industry_name = ?
            ORDER BY symbol
            """,
            [as_of_iso, industry_name],
        ).fetchall()
        return [r[0] for r in rows]
    finally:
        conn.close()


def get_industry_class_asof(symbol: str, as_of: str) -> str | None:
    """返回 ``symbol`` 在 ``as_of`` 当日所属的一级行业名；无既有分类 → ``None``。

    与 :func:`get_industry_stocks_asof` 同源（同一 PIT 表、同 ``start_date <= as_of`` 语义），
    只是按单票查询。表不存在 / 无数据 → ``None``。
    """
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "industry_class_pit"):
            return None
        as_of_iso = _to_iso_date(as_of)
        row = conn.execute(
            "SELECT industry_name FROM industry_class_pit "
            "WHERE symbol = ? AND start_date <= ? "
            "ORDER BY start_date DESC LIMIT 1",
            [str(symbol).strip().zfill(6), as_of_iso],
        ).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


# ── 财务指标 ──

def insert_financial_data(df: pd.DataFrame) -> int:
    """写入财务指标到 DB（按 symbol + report_period 去重追加）。

    上游列名逐列实测映射见 ``_FINANCIAL_COL_MAP``（含 ``total_revenue`` → ``revenue``）。
    ``report_period`` 为 NOT NULL，由 ``fundamental._parse_sina_abstract`` 补齐。
    """
    conn = get_connection(read_only=False)
    try:
        _ensure_tables(conn)
        if df.empty:
            return 0
        df = df.rename(
            columns={k: v for k, v in _FINANCIAL_COL_MAP.items() if k in df.columns}
        )
        df = df.loc[:, ~df.columns.duplicated()]
        _assert_key_not_null(df, ("symbol", "report_period"), "insert_financial_data")
        df["symbol"] = df["symbol"].astype(str).str.strip()
        # 两侧 report_period 归一到 str（DB 为 VARCHAR）：避免 pandas 3.x 合并键异构类型报错。
        df["report_period"] = df["report_period"].astype(str)
        existing = conn.execute("SELECT symbol, report_period FROM financial_data").fetchall()
        if existing:
            keys = pd.DataFrame(existing, columns=["symbol", "report_period"])
            keys["symbol"] = keys["symbol"].astype(str)
            keys["report_period"] = keys["report_period"].astype(str)
            df = df.merge(keys, on=["symbol", "report_period"], how="left", indicator=True)
            df = df[df["_merge"] == "left_only"].drop(columns=["_merge"])
        if df.empty:
            return 0
        return _explicit_insert(conn, "financial_data", df, ("symbol", "report_period"))
    finally:
        conn.close()


def get_financial_data(symbol: str, n_periods: int = 4) -> pd.DataFrame:
    """从 DB 读取某只股票最近 N 期财务数据"""
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "financial_data"):
            return pd.DataFrame()
        return conn.execute("""
            SELECT * FROM financial_data
            WHERE symbol = ?
            ORDER BY report_period DESC
            LIMIT ?
        """, [symbol, n_periods]).df()
    finally:
        conn.close()


def get_latest_financial(symbol: str) -> dict | None:
    """获取某只股票最新一期财务数据（返回 dict 方便 get()）"""
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "financial_data"):
            return None
        r = conn.execute(
            "SELECT * FROM financial_data WHERE symbol = ? ORDER BY report_period DESC LIMIT 1",
            [symbol]
        ).fetchone()
        if r is None:
            return None
        cols = [d[0] for d in conn.execute("DESCRIBE financial_data").fetchall()]
        return dict(zip(cols, r))
    finally:
        conn.close()


# ── 涨停板池 ──

def insert_zt_pool(df: pd.DataFrame, trade_date: str, pool_type: str) -> int:
    """写入涨停板池数据（先删当天同类型再插入）。

    上游 ``_fetch_zt_pool`` / ``_fetch_zt_strong`` / ``_fetch_zt_broken`` /
    ``_fetch_zt_previous`` 产出的是 ``code`` 列（**非** ``symbol``），必须归一为标准列名，
    否则 NOT NULL 的 ``symbol`` 缺席 → 写入静默失败（本批修复目标之一）。
    """
    conn = get_connection(read_only=False)
    try:
        _ensure_tables(conn)
        if df.empty:
            return 0
        df = df.copy()
        df = _rename_to_standard_keys(df)          # code → symbol
        _assert_key_not_null(df, ("symbol",), "insert_zt_pool")
        # 归一为 datetime.date：DELETE 与写入都必须与 DATE 列同型，否则
        # `trade_date = '20260928'` 会抛 ConversionException（同删同插的第 2 次调用即炸）。
        td = pd.to_datetime(trade_date).date()
        df["trade_date"] = td
        df["pool_type"] = pool_type
        # 守卫(a)：涨停池归属日必须是真实交易日（须在 daily_kline 日历内）。
        # 🔴 必须放在 DELETE **之前** —— 一旦拒写，则「一行不删、一行不落」，
        #    否则会出现「旧数据已删、新数据被拒」的空洞。
        # 根因：调用方 data/zt_pool.py 用 wall-clock `_today_str()` 定归属日，
        # 节假日跑调度就会把非交易日当成交易日写入（实测污染 2026-10-07 / 52 行）。
        # 同族先例：insert_fund_flow_snapshot（本文件守卫(a)）。
        _ensure_trade_dates_are_trading_days(conn, [td], subject="涨停板池归属日")
        conn.execute("DELETE FROM zt_pool_daily WHERE trade_date = ? AND pool_type = ?",
                      [td, pool_type])
        return _explicit_insert(conn, "zt_pool_daily", df,
                                ("symbol", "trade_date", "pool_type"))
    finally:
        conn.close()


def get_zt_pool_db(trade_date: str = None, pool_type: str = None) -> pd.DataFrame:
    """从 DB 读取涨停板池"""
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "zt_pool_daily"):
            return pd.DataFrame()
        if trade_date is None:
            r = conn.execute("SELECT MAX(trade_date) FROM zt_pool_daily").fetchone()
            if r is None or r[0] is None:
                return pd.DataFrame()
            trade_date = str(r[0])
        else:
            # 归一为 ISO：DATE 列与 'YYYYMMDD' 直接比较会被 DuckDB 拒（ConversionException）。
            trade_date = _to_iso_date(trade_date)
        if pool_type:
            return conn.execute(
                "SELECT * FROM zt_pool_daily WHERE trade_date = ? AND pool_type = ? ORDER BY pct_change DESC",
                [trade_date, pool_type]
            ).df()
        return conn.execute(
            "SELECT * FROM zt_pool_daily WHERE trade_date = ? ORDER BY pool_type, pct_change DESC",
            [trade_date]
        ).df()
    finally:
        conn.close()


# ── 龙虎榜 ──

def insert_lhb_daily(df: pd.DataFrame) -> int:
    """写入龙虎榜日数据（去重追加）。

    上游 merged 产出 ``code`` / ``date`` 列（**非** ``symbol`` / ``trade_date``），
    见 ``lhb.get_lhb_daily``。
    """
    conn = get_connection(read_only=False)
    try:
        _ensure_tables(conn)
        if df.empty:
            return 0
        df = df.copy()
        df = _rename_to_standard_keys(df)          # code → symbol
        if "trade_date" not in df.columns and "date" in df.columns:
            df["trade_date"] = df["date"]
        _assert_key_not_null(df, ("symbol", "trade_date"), "insert_lhb_daily")
        df["symbol"] = df["symbol"].astype(str).str.strip()
        # 归一到 datetime64：DB 侧 DATE → datetime.date，直接与 datetime64 合并会抛
        # ValueError（pandas 3.x 禁止 datetime64↔object 合并键）→ 二次调用写库失败。
        df["trade_date"] = pd.to_datetime(df["trade_date"], errors="coerce")
        existing = conn.execute("SELECT symbol, trade_date FROM lhb_daily").fetchall()
        if existing:
            keys = pd.DataFrame(existing, columns=["symbol", "trade_date"])
            keys["symbol"] = keys["symbol"].astype(str)
            keys["trade_date"] = pd.to_datetime(keys["trade_date"])
            df = df.merge(keys, on=["symbol", "trade_date"], how="left", indicator=True)
            df = df[df["_merge"] == "left_only"].drop(columns=["_merge"])
        if df.empty:
            return 0
        return _explicit_insert(conn, "lhb_daily", df, ("symbol", "trade_date"))
    finally:
        conn.close()


def get_lhb_daily_db(trade_date: str = None) -> pd.DataFrame:
    """从 DB 读取龙虎榜日数据"""
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "lhb_daily"):
            return pd.DataFrame()
        if trade_date is None:
            r = conn.execute("SELECT MAX(trade_date) FROM lhb_daily").fetchone()
            if r is None or r[0] is None:
                return pd.DataFrame()
            trade_date = str(r[0])
        else:
            # 归一为 ISO：DATE 列与 'YYYYMMDD' 直接比较会被 DuckDB 拒（ConversionException）。
            trade_date = _to_iso_date(trade_date)
        return conn.execute(
            "SELECT * FROM lhb_daily WHERE trade_date = ?", [trade_date]
        ).df()
    finally:
        conn.close()


# ── 融资融券 ──

def insert_margin_data(df: pd.DataFrame) -> int:
    """写入融资融券数据（去重追加）"""
    conn = get_connection(read_only=False)
    try:
        _ensure_tables(conn)
        if df.empty:
            return 0
        existing = conn.execute("SELECT trade_date, market FROM margin_data").fetchall()
        if existing:
            keys = pd.DataFrame(existing, columns=["trade_date", "market"])
            # DuckDB DATE → datetime.date；与 pandas 的 datetime64 直接 merge 会抛
            # ValueError（pandas 3.x 不允许 datetime64 与 object 列合并键）→ 先归一到 datetime64。
            keys["trade_date"] = pd.to_datetime(keys["trade_date"])
            df = df.merge(keys, on=["trade_date", "market"], how="left", indicator=True)
            df = df[df["_merge"] == "left_only"].drop(columns=["_merge"])
        if df.empty:
            return 0
        conn.register("write_df", df)
        try:
            # 显式按列名映射：write_df 只含表内业务列，避免「按位置 INSERT」因列数/顺序
            # 不一致而炸。updated_at 由表默认值 CURRENT_TIMESTAMP 填充（对齐 insert_northbound_flow）。
            conn.execute("""
                INSERT INTO margin_data
                    (trade_date, market, margin_balance, margin_buy,
                     short_balance, short_sell, net_margin)
                SELECT
                    trade_date, market, margin_balance, margin_buy,
                    short_balance, short_sell, net_margin
                FROM write_df
            """)
        finally:
            # 🔴 异常安全：get_connection() 是进程级单例且 close() 为 no-op，execute 抛异常
            #    （如 df 缺列 → BinderException）时若不走 finally，write_df 注册会残留在
            #    共享连接上跨调用污染（M14-C）。
            conn.unregister("write_df")
        return len(df)
    finally:
        conn.close()


def get_margin_data_db(market: str = None, n_days: int = 60) -> pd.DataFrame:
    """从 DB 读取融资融券数据"""
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "margin_data"):
            return pd.DataFrame()
        if market:
            return conn.execute("""
                SELECT * FROM margin_data WHERE market = ?
                ORDER BY trade_date DESC LIMIT ?
            """, [market, n_days]).df()
        return conn.execute("""
            SELECT * FROM margin_data ORDER BY trade_date DESC LIMIT ?
        """, [n_days]).df()
    finally:
        conn.close()


def is_margin_cached(date: str = None) -> bool:
    """判断是否有当天的融资融券数据"""
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "margin_data"):
            return False
        if date is None:
            date = datetime.now().strftime("%Y-%m-%d")
        r = conn.execute("SELECT COUNT(*) FROM margin_data WHERE trade_date = ?", [date]).fetchone()
        return r[0] > 0 if r else False
    finally:
        conn.close()


# ── 交易台账（trade_ledger）：唯一权威持仓来源 ──
# 取代 data_cache/portfolio_state.json。两阶段「挂单 → 结算」：
#   1) D 日 --commit 只写 status='PENDING' 挂单（trade_date=NULL，plan_date=D）；
#   2) 下一次运行时按 daily_kline 取「第一个 trade_date > plan_date 且 <= as_of 的开盘价」
#      结算回写 price/trade_date/fee/amount → status='FILLED'。
# 结构上消灭旧实现的 'NEXT_OPEN' 魔法字符串：trade_date 一定是真实交易日，price 一定是
# 真实开盘价；顺带免费得到「计划参考价 vs 真实成交价」的实测滑点地面真值。
# ⚠️ 费率一律复用 backtest/minute_model.py（纯函数，读 config 常量），不要再造第 4 份。

_LEDGER_SIDES = ("BUY", "SELL")
_LEDGER_STATUSES = ("PENDING", "FILLED", "VOID")
_LEDGER_KEY_COLS = ("ledger_id", "symbol", "side", "status", "plan_date", "shares", "mode")


def _norm_ledger_date(value):
    """把单个日期值归一为 ISO ``'YYYY-MM-DD'``；``None`` / ``NaT`` / ``NaN`` → ``None``。

    与 :func:`_to_iso_date` 的区别：本函数**允许空值并保持为 None**（映射为 SQL NULL）。
    严禁对 ``None``/``NaT`` 调 ``_to_iso_date``（``pd.to_datetime('NaT')`` 得 NaT，
    ``strftime`` 会产出 ``'NaT'`` 字符串污染 DATE 列）。
    """
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    return _to_iso_date(value)


def _normalize_ledger_dates(df: pd.DataFrame) -> pd.DataFrame:
    """归一 ``plan_date`` / ``trade_date``：ISO 字符串；``trade_date`` 空值保持 ``None``。"""
    out = df.copy()
    if "plan_date" in out.columns:
        out["plan_date"] = out["plan_date"].map(_norm_ledger_date)
    if "trade_date" in out.columns:
        out["trade_date"] = out["trade_date"].map(_norm_ledger_date)
    return out


def _validate_trade_ledger(df: pd.DataFrame) -> None:
    """写入前的强校验：任何违规一律 ``raise``（严禁静默吞掉非法台账）。"""
    _assert_key_not_null(df, ("ledger_id", "symbol", "side", "status",
                              "plan_date", "shares"), "insert_trade_ledger")
    ids = df["ledger_id"].astype(str)
    if (ids.str.strip() == "").any():
        raise ValueError("insert_trade_ledger: ledger_id 含空字符串，拒绝写入")
    dup = sorted(ids[ids.duplicated()].unique().tolist())
    if dup:
        raise ValueError(f"insert_trade_ledger: ledger_id 重复 {dup}，拒绝写入")
    bad_side = sorted(set(df["side"].astype(str)) - set(_LEDGER_SIDES))
    if bad_side:
        raise ValueError(
            f"insert_trade_ledger: 非法 side {bad_side}（仅允许 {list(_LEDGER_SIDES)}）")
    bad_status = sorted(set(df["status"].astype(str)) - set(_LEDGER_STATUSES))
    if bad_status:
        raise ValueError(
            f"insert_trade_ledger: 非法 status {bad_status}（仅允许 {list(_LEDGER_STATUSES)}）")
    shares = pd.to_numeric(df["shares"], errors="coerce")
    if shares.isna().any() or (shares <= 0).any():
        raise ValueError("insert_trade_ledger: shares 必须为正数，拒绝写入")

    status = df["status"].astype(str)
    td = df["trade_date"] if "trade_date" in df.columns else pd.Series(
        [None] * len(df), index=df.index)
    td_present = td.notna()
    viol = status.eq("PENDING") & td_present
    if viol.any():
        raise ValueError(
            f"insert_trade_ledger: status='PENDING' 却给了 trade_date（行 "
            f"{df.index[viol].tolist()}），拒绝写入")
    price = df["price"] if "price" in df.columns else pd.Series(
        [None] * len(df), index=df.index)
    viol = status.eq("FILLED") & (~td_present | price.isna())
    if viol.any():
        raise ValueError(
            f"insert_trade_ledger: status='FILLED' 缺 trade_date/price（行 "
            f"{df.index[viol].tolist()}），拒绝写入")


def insert_trade_ledger(df: pd.DataFrame, *, mode: str = "paper") -> int:
    """把交易台账写入 ``trade_ledger``（按 ``ledger_id`` upsert → 重复导入幂等）。

    上游 ``code`` / ``代码`` 列经 :func:`_rename_to_standard_keys` 归一为 ``symbol``。
    ``plan_date`` / ``trade_date`` 归一为 ISO；``trade_date`` 空值保持 NULL
    （``status='PENDING'`` 时必须为空）。写前调用 :func:`_validate_trade_ledger`
    做**响亮校验**。返回写入行数。
    """
    conn = get_connection(read_only=False)
    try:
        _ensure_tables(conn)
        if df is None or df.empty:
            return 0
        out = _rename_to_standard_keys(df.copy())      # code → symbol
        if "symbol" not in out.columns:
            raise ValueError(
                f"insert_trade_ledger: 缺少 symbol 列（现有列={list(out.columns)}）")
        if "name" not in out.columns:
            out["name"] = None
        out["mode"] = mode
        out = _normalize_ledger_dates(out)
        _validate_trade_ledger(out)
        out["shares"] = pd.to_numeric(out["shares"]).astype("int64")
        return _upsert_by_key(conn, "trade_ledger", out,
                              _LEDGER_KEY_COLS, conflict_cols="ledger_id")
    finally:
        conn.close()


def get_trade_ledger(symbol=None, start=None, end=None, mode=None,
                     status=None) -> pd.DataFrame:
    """读交易台账。

    ``start`` / ``end`` 过滤 ``plan_date``（ISO 归一后比较；DATE 列与非 ISO 串直接比较
    会被 DuckDB 拒）。``symbol`` / ``mode`` / ``status`` 为等值过滤。全部为空即读全表。
    """
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "trade_ledger"):
            return pd.DataFrame()
        where: list[str] = []
        params: list = []
        if symbol is not None:
            where.append("symbol = ?")
            params.append(str(symbol))
        if mode is not None:
            where.append("mode = ?")
            params.append(str(mode))
        if status is not None:
            where.append("status = ?")
            params.append(str(status))
        if start is not None:
            where.append("plan_date >= ?")
            params.append(_to_iso_date(start))
        if end is not None:
            where.append("plan_date <= ?")
            params.append(_to_iso_date(end))
        sql = "SELECT * FROM trade_ledger"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY plan_date, symbol, ledger_id"
        return conn.execute(sql, params).df()
    finally:
        conn.close()


def delete_trade_ledger(ledger_ids=None, *, mode=None, status=None,
                        start=None, end=None) -> int:
    """按条件删除台账行，返回删除行数。

    **必须至少给一个筛选条件**（``ledger_ids`` / ``mode`` / ``status`` / ``start`` / ``end``），
    否则 ``raise`` —— 防止空条件把整表删光。``start`` / ``end`` 过滤 ``plan_date``。
    """
    if (ledger_ids is None and mode is None and status is None
            and start is None and end is None):
        raise ValueError(
            "delete_trade_ledger: 必须至少给一个筛选条件"
            "（ledger_ids/mode/status/start/end），拒绝空条件删除整表")
    conn = get_connection(read_only=False)
    try:
        _ensure_tables(conn)
        where: list[str] = []
        params: list = []
        if ledger_ids is not None:
            ids = [str(i) for i in ledger_ids]
            if not ids:
                raise ValueError("delete_trade_ledger: ledger_ids 为空列表，拒绝执行")
            where.append("ledger_id IN (" + ", ".join(["?"] * len(ids)) + ")")
            params.extend(ids)
        if mode is not None:
            where.append("mode = ?")
            params.append(str(mode))
        if status is not None:
            where.append("status = ?")
            params.append(str(status))
        if start is not None:
            where.append("plan_date >= ?")
            params.append(_to_iso_date(start))
        if end is not None:
            where.append("plan_date <= ?")
            params.append(_to_iso_date(end))
        n_before = conn.execute("SELECT COUNT(*) FROM trade_ledger").fetchone()[0]
        conn.execute("DELETE FROM trade_ledger WHERE " + " AND ".join(where), params)
        n_after = conn.execute("SELECT COUNT(*) FROM trade_ledger").fetchone()[0]
        return int(n_before - n_after)
    finally:
        conn.close()


def _settle_rows(pending: pd.DataFrame, kline: pd.DataFrame, as_of) -> pd.DataFrame:
    """**纯函数**（无 IO）：把挂单按 ``kline`` 结算为 FILLED。

    对每条 ``status='PENDING'`` 的行，在 ``kline``（同 ``symbol``）中取第一个
    ``trade_date > plan_date`` 且 ``trade_date <= as_of`` 的那一行，用其 ``open`` 作为
    真实成交价：

    * ``price = round(open, 2)``、``trade_date`` = 该日、``amount = price * shares``、
      ``fee = buy_cost(amount)`` / ``sell_cost(amount)``（按 ``side``）、``status='FILLED'``；
    * **窗口内找不到任何交易日 → 原样保持 PENDING**（不报错、不瞎填）。

    返回与 ``pending`` 等长、等索引的 DataFrame。
    """
    from backtest.minute_model import buy_cost, round_price, sell_cost

    out = pending.copy()
    if out.empty:
        return out
    for col in ("price", "trade_date", "amount", "fee"):
        if col not in out.columns:
            out[col] = None
    if kline is None or kline.empty:
        return out
    k = kline.copy()
    k["symbol"] = k["symbol"].astype(str)
    k["trade_date"] = pd.to_datetime(k["trade_date"])
    as_of_ts = pd.Timestamp(_to_iso_date(as_of)) if as_of is not None else None

    for idx in out.index:
        if str(out.at[idx, "status"]) != "PENDING":
            continue
        sym = str(out.at[idx, "symbol"])
        plan_ts = pd.Timestamp(_to_iso_date(out.at[idx, "plan_date"]))
        sub = k[(k["symbol"] == sym) & (k["trade_date"] > plan_ts)]
        if as_of_ts is not None:
            sub = sub[sub["trade_date"] <= as_of_ts]
        if sub.empty:
            continue                                  # 窗口内无交易日 → 保持 PENDING
        fill = sub.sort_values("trade_date").iloc[0]
        price = round_price(float(fill["open"]))
        shares = int(out.at[idx, "shares"])
        amount = price * shares
        side = str(out.at[idx, "side"])
        out.at[idx, "price"] = price
        # trade_date 列可能是 datetime64：写回须用 Timestamp（python date 会被 dtype 拒）
        out.at[idx, "trade_date"] = pd.Timestamp(fill["trade_date"])
        out.at[idx, "amount"] = amount
        out.at[idx, "fee"] = float(buy_cost(amount) if side == "BUY" else sell_cost(amount))
        out.at[idx, "status"] = "FILLED"
    return out


_LEDGER_COLS = ("ledger_id", "symbol", "name", "side", "status", "plan_date",
                "plan_price", "trade_date", "price", "shares", "fee", "amount",
                "reason", "mode")


def settle_pending_orders(as_of=None, *, mode="paper") -> pd.DataFrame:
    """结算 ``mode`` 下的全部 PENDING 挂单，返回结算报告（含 ``result`` 列）。

    ``result`` ∈ ``{'settled', 'still_pending'}``：``settled`` 为本次用真实开盘价成交并
    回写的行；``still_pending`` 为窗口内无交易日、仍挂着的行。FILLED 行经
    :func:`insert_trade_ledger` 按同一 ``ledger_id`` upsert 回写。
    """
    conn = get_connection(read_only=False)
    try:
        _ensure_tables(conn)
        pending = _fetch_df(
            conn,
            "SELECT " + ", ".join(_LEDGER_COLS) + " FROM trade_ledger "
            "WHERE status = 'PENDING' AND mode = ? "
            "ORDER BY plan_date, symbol, ledger_id", [mode])
        if pending.empty:
            pending["result"] = pd.Series(dtype=object)
            return pending
        syms = sorted(pending["symbol"].astype(str).unique().tolist())
        min_plan = pd.to_datetime(pending["plan_date"]).min()
        kline = _fetch_df(
            conn,
            "SELECT symbol, trade_date, open FROM daily_kline "
            "WHERE symbol IN (" + ", ".join(["?"] * len(syms)) + ") "
            "AND trade_date > ? ORDER BY symbol, trade_date",
            [*syms, _to_iso_date(min_plan)])
    finally:
        conn.close()

    settled = _settle_rows(pending, kline, as_of)
    settled["result"] = settled["status"].astype(str).map(
        lambda s: "settled" if s == "FILLED" else "still_pending")
    filled = settled[settled["result"] == "settled"]
    if not filled.empty:
        insert_trade_ledger(filled.drop(columns=["result"]), mode=mode)
    return settled


def _fifo_match(filled: pd.DataFrame):
    """**纯函数**：对 FILLED 台账按 ``(symbol, trade_date, ledger_id)`` 升序 FIFO 配平。

    返回 ``(open_lots, realized)``：

    * ``open_lots``：``list[dict]``，未平仓 lot（``symbol/name/buy_date/buy_price/
      shares/fee_per_share``）；
    * ``realized``：``list[dict]``，每笔卖出的已实现盈亏明细（``pnl = 卖出净额 − 配对成本``，
      其中配对成本含买方分摊费用）。

    卖出量超过该 symbol 累计持仓 → ``raise``（不许静默出现负仓）。
    """
    open_lots: list[dict] = []
    realized: list[dict] = []
    if filled is None or filled.empty:
        return open_lots, realized
    df = filled.copy()
    df["trade_date"] = pd.to_datetime(df["trade_date"])
    df = df.sort_values(["symbol", "trade_date", "ledger_id"], kind="mergesort")
    for _, r in df.iterrows():
        sym = str(r["symbol"])
        shares = int(r["shares"])
        price = float(r["price"])
        fee = float(r["fee"]) if pd.notna(r.get("fee")) else 0.0
        if str(r["side"]) == "BUY":
            open_lots.append({
                "symbol": sym,
                "name": r.get("name"),
                "buy_date": pd.Timestamp(r["trade_date"]).date(),
                "buy_price": price,
                "shares": shares,
                "fee_per_share": (fee / shares) if shares else 0.0,
            })
            continue
        # SELL：从该 symbol 的未平仓 lots 里 FIFO 扣减
        sym_lots = [lot for lot in open_lots if lot["symbol"] == sym]
        avail = sum(lot["shares"] for lot in sym_lots)
        if shares > avail:
            raise ValueError(
                f"_fifo_match: {sym} 卖出 {shares} 股超过累计持仓 {avail} 股"
                f"（ledger_id={r['ledger_id']}），拒绝产生负仓")
        take_left = shares
        matched_cost = 0.0
        for lot in sym_lots:
            if take_left <= 0:
                break
            take = min(lot["shares"], take_left)
            matched_cost += lot["buy_price"] * take + lot["fee_per_share"] * take
            lot["shares"] -= take
            take_left -= take
        realized.append({
            "symbol": sym,
            "name": r.get("name"),
            "sell_date": pd.Timestamp(r["trade_date"]).date(),
            "sell_price": price,
            "shares": shares,
            "proceeds": price * shares - fee,
            "matched_cost": matched_cost,
            "pnl": price * shares - fee - matched_cost,
        })
        open_lots = [lot for lot in open_lots if lot["shares"] > 0]
    return open_lots, realized


_POSITION_COLS = ["symbol", "name", "buy_date", "buy_price", "shares", "days", "cost"]


def reconstruct_positions(mode="paper", as_of=None) -> pd.DataFrame:
    """从 FILLED 台账 FIFO 重建未平仓持仓（唯一权威持仓来源）。

    返回列 ``symbol, name, buy_date, buy_price, shares, days, cost``；``days`` 为自
    ``buy_date`` 起的**交易日数**（用 ``daily_kline`` 数，``as_of`` 为空则到该股最新交易日）；
    ``cost`` 为该 lot 的买入成本（含分摊买入费）。卖出量超过累计持仓 → ``raise``。
    """
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "trade_ledger"):
            return pd.DataFrame(columns=_POSITION_COLS)
        filled = _fetch_df(
            conn,
            "SELECT ledger_id, symbol, name, side, trade_date, price, shares, fee "
            "FROM trade_ledger WHERE status = 'FILLED' AND mode = ? "
            "ORDER BY symbol, trade_date, ledger_id", [mode])
        open_lots, _ = _fifo_match(filled)
        if not open_lots:
            return pd.DataFrame(columns=_POSITION_COLS)
        syms = sorted({lot["symbol"] for lot in open_lots})
        params: list = list(syms)
        sql = ("SELECT symbol, trade_date FROM daily_kline "
               "WHERE symbol IN (" + ", ".join(["?"] * len(syms)) + ")")
        if as_of is not None:
            sql += " AND trade_date <= ?"
            params.append(_to_iso_date(as_of))
        sql += " ORDER BY symbol, trade_date"
        kd = _fetch_df(conn, sql, params)
    finally:
        conn.close()

    dates_by_sym: dict[str, list] = {}
    for sym, td in kd.itertuples(index=False):
        dates_by_sym.setdefault(str(sym), []).append(pd.Timestamp(td).date())

    rows = []
    for lot in open_lots:
        lst = dates_by_sym.get(lot["symbol"], [])
        idx = bisect.bisect_right(lst, lot["buy_date"])
        days = len(lst) - idx
        rows.append({
            "symbol": lot["symbol"],
            "name": lot["name"],
            "buy_date": lot["buy_date"],
            "buy_price": lot["buy_price"],
            "shares": lot["shares"],
            "days": int(days),
            "cost": round(lot["buy_price"] * lot["shares"]
                          + lot["fee_per_share"] * lot["shares"], 2),
        })
    return pd.DataFrame(rows, columns=_POSITION_COLS)


def compute_cash_balance(initial_cash: float, mode="paper") -> float:
    """纸面现金余额 = ``initial_cash − Σ(BUY amount+fee) + Σ(SELL amount−fee)``。

    只计 ``status='FILLED'`` 的成交（PENDING 尚未成交，不动现金）。
    """
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "trade_ledger"):
            return float(initial_cash)
        rows = conn.execute(
            "SELECT side, amount, fee FROM trade_ledger "
            "WHERE status = 'FILLED' AND mode = ?", [mode]).fetchall()
    finally:
        conn.close()
    cash = float(initial_cash)
    for side, amount, fee in rows:
        amt = float(amount) if amount is not None else 0.0
        f = float(fee) if fee is not None else 0.0
        if str(side) == "BUY":
            cash -= amt + f
        elif str(side) == "SELL":
            cash += amt - f
    return cash


def realized_pnl(mode="paper") -> pd.DataFrame:
    """按 symbol 汇总已实现盈亏（FIFO 配平后）。

    返回列 ``symbol, realized_pnl, shares_sold, trade_count``（无成交则空表）。
    """
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "trade_ledger"):
            return pd.DataFrame(columns=["symbol", "realized_pnl",
                                         "shares_sold", "trade_count"])
        filled = _fetch_df(
            conn,
            "SELECT ledger_id, symbol, name, side, trade_date, price, shares, fee "
            "FROM trade_ledger WHERE status = 'FILLED' AND mode = ? "
            "ORDER BY symbol, trade_date, ledger_id", [mode])
    finally:
        conn.close()
    _, realized = _fifo_match(filled)
    if not realized:
        return pd.DataFrame(columns=["symbol", "realized_pnl",
                                     "shares_sold", "trade_count"])
    rdf = pd.DataFrame(realized)
    return rdf.groupby("symbol", as_index=False).agg(
        realized_pnl=("pnl", "sum"),
        shares_sold=("shares", "sum"),
        trade_count=("pnl", "size"),
    )


# ── 北向资金 ──

def insert_northbound_flow(df: pd.DataFrame) -> int:
    """写入北向资金日数据（去重追加）"""
    conn = get_connection(read_only=False)
    try:
        _ensure_tables(conn)
        if df.empty:
            return 0
        existing = conn.execute("SELECT trade_date FROM northbound_flow").fetchall()
        if existing:
            existing_dates = {str(r[0]) for r in existing}
            df = df[~df["trade_date"].astype(str).isin(existing_dates)]
        if df.empty:
            return 0
        conn.register("write_df", df)
        try:
            # 显式按列名映射：write_df 只包含 API 提供的字段，
            # 与表结构 (trade_date,total_buy,total_sell,...) 不一致时也能正确写入
            conn.execute("""
                INSERT INTO northbound_flow
                    (trade_date, total_buy, total_sell, net_flow, sh_buy, sh_sell, sz_buy, sz_sell)
                SELECT
                    trade_date, total_buy, total_sell, net_flow, sh_buy, sh_sell, sz_buy, sz_sell
                FROM write_df
            """)
        finally:
            # 🔴 异常安全：get_connection() 是进程级单例且 close() 为 no-op，execute 抛异常
            #    （如 df 缺列 → BinderException）时若不走 finally，write_df 注册会残留在
            #    共享连接上跨调用污染（M14-C）。
            conn.unregister("write_df")
        return len(df)
    finally:
        conn.close()


def get_northbound_flow_db(n_days: int = 200) -> pd.DataFrame:
    """从 DB 读取北向资金历史"""
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "northbound_flow"):
            return pd.DataFrame()
        return conn.execute(
            "SELECT * FROM northbound_flow ORDER BY trade_date DESC LIMIT ?", [n_days]
        ).df()
    finally:
        conn.close()


def insert_northbound_summary(df: pd.DataFrame) -> int:
    """写入沪深港通当日市场汇总（**完整替换该交易日集合**，PK=(trade_date, board)）。

    入参 = **物理列** df（中文业务列 → 物理列的映射由领域层 ``data.northbound`` 完成，
    与 ``insert_stock_profitability`` 的分工一致）。

    🔴 **先删后写**：``INSERT OR REPLACE`` / 单纯 upsert **不会删除**被挤出窗口的旧成员
    （如上游某日少了一个板块）⇒ 集合会残留陈旧行。完整替换必须显式 DELETE（仓内铁律 12）。
    删除范围 = 本批 df 覆盖到的所有 ``trade_date``（同一交易日的全板块一起替换）。
    复用 ``_explicit_insert``：它已具备「按列名 + NOT NULL 强校验 + 缺列响亮失败」。
    """
    conn = get_connection(read_only=False)
    try:
        _ensure_tables(conn)
        if df.empty:
            return 0
        # 删除用独立名注册，避免与 _explicit_insert 内部对 ``write_df`` 的注册/注销冲突。
        conn.register("del_df", df)
        try:
            # 🔴 DELETE + INSERT 必须在同一事务内：否则「缺 PK 列 → _explicit_insert 抛错」
            #    时，DELETE 已经把当天旧行删了 → **静默丢数据**（响亮失败却损坏了表）。
            conn.execute("BEGIN TRANSACTION")
            try:
                conn.execute(
                    "DELETE FROM northbound_summary "
                    "WHERE trade_date IN "
                    "(SELECT DISTINCT CAST(trade_date AS DATE) FROM del_df)"
                )
                n = _explicit_insert(
                    conn, "northbound_summary", df, ("trade_date", "board"))
                conn.execute("COMMIT")
                return n
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.unregister("del_df")
    finally:
        conn.close()


def get_northbound_summary_db() -> pd.DataFrame:
    """读取「最新交易日的全部板块行」的北向市场汇总（返回**物理列**）。

    语义显式 = 最新一天的整个截面（每板块一行）。**不用 ``LIMIT n_days``** —— 旧
    ``fetch_northbound_summary`` 的 ``n_days=1`` 把「行数」当「天数」用，正是**汇总/成交额
    两实体被塞进同一函数**的翻车温床之一。表不存在 → 返回空 DataFrame。
    """
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "northbound_summary"):
            return pd.DataFrame()
        return conn.execute(
            "SELECT * FROM northbound_summary "
            "WHERE trade_date = (SELECT MAX(trade_date) FROM northbound_summary) "
            "ORDER BY board"
        ).df()
    finally:
        conn.close()


# ── 盈利能力快照 ──

def insert_stock_profitability(df: pd.DataFrame) -> int:
    """写入全市场盈利能力快照（全量替换）。

    上游 ``_fetch_profitability_data`` 产出 ``code`` / ``profit_growth`` 列：
    ``code`` → ``symbol``（NOT NULL，缺席则写入静默失败）；
    ``profit_growth`` → 表 ``net_profit_growth``。
    """
    conn = get_connection(read_only=False)
    try:
        _ensure_tables(conn)
        if df.empty:
            return 0
        df = df.copy()
        df = _rename_to_standard_keys(df)          # code → symbol
        if "net_profit_growth" not in df.columns and "profit_growth" in df.columns:
            df["net_profit_growth"] = df["profit_growth"]
        _assert_key_not_null(df, ("symbol",), "insert_stock_profitability")
        conn.execute("DELETE FROM stock_profitability")
        return _explicit_insert(conn, "stock_profitability", df, ("symbol",))
    finally:
        conn.close()


def get_profitability_db() -> pd.DataFrame:
    """从 DB 读取盈利能力快照"""
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "stock_profitability"):
            return pd.DataFrame()
        return conn.execute("SELECT * FROM stock_profitability").df()
    finally:
        conn.close()


def is_profitability_fresh(max_age_hours: int = 4) -> bool:
    """判断盈利能力数据是否仍在有效期内"""
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "stock_profitability"):
            return False
        r = conn.execute("SELECT MAX(updated_at) FROM stock_profitability").fetchone()
        if r is None or r[0] is None:
            return False
        age = (datetime.now() - r[0]).total_seconds() / 3600
        return age < max_age_hours
    finally:
        conn.close()


# ── 股票新闻 ──

def insert_stock_news(df: pd.DataFrame) -> int:
    """写入股票新闻（去重追加）。

    上游子集列 ``[symbol, pub_date, title, sentiment_score]``（见 ``sentiment.fetch_stock_news``）。
    """
    conn = get_connection(read_only=False)
    try:
        _ensure_tables(conn)
        if df.empty:
            return 0
        df = df.copy()
        _assert_key_not_null(df, ("symbol", "pub_date"), "insert_stock_news")
        df["symbol"] = df["symbol"].astype(str).str.strip()
        # 两侧 pub_date 归一到 datetime64：DB 侧 DATE → datetime.date，pandas 3.x 禁止
        # datetime64↔object 合并键 → 二次调用写库失败。
        df["pub_date"] = pd.to_datetime(df["pub_date"], errors="coerce")
        existing = conn.execute("SELECT symbol, pub_date, title FROM stock_news").fetchall()
        if existing:
            keys = pd.DataFrame(existing, columns=["symbol", "pub_date", "title"])
            keys["symbol"] = keys["symbol"].astype(str)
            keys["pub_date"] = pd.to_datetime(keys["pub_date"])
            df = df.merge(keys, on=["symbol", "pub_date", "title"], how="left", indicator=True)
            df = df[df["_merge"] == "left_only"].drop(columns=["_merge"])
        if df.empty:
            return 0
        return _explicit_insert(conn, "stock_news", df, ("symbol", "pub_date"))
    finally:
        conn.close()


def get_stock_news_db(symbol: str, n_days: int = 30) -> pd.DataFrame:
    """从 DB 读取股票新闻"""
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "stock_news"):
            return pd.DataFrame()
        from datetime import datetime, timedelta
        cutoff = (datetime.now() - timedelta(days=n_days)).strftime("%Y-%m-%d")
        return conn.execute("""
            SELECT * FROM stock_news
            WHERE symbol = ? AND pub_date >= ?
            ORDER BY pub_date DESC
        """, [symbol, cutoff]).df()
    finally:
        conn.close()


# ══════════════════ 常驻哨兵：等值查静默丢行自检 ══════════════════

# 故障背景（2026-09-19 实测，勿再重复调查）：
#   DuckDB 的 filter_pushdown 优化器配合「过期行组 zone-map 统计」，会把
#   `WHERE symbol = ?` 之类等值谓词整块下推跳过，**静默返回看似正常的空集**：
#   5,241/5,252 只股票、110,523 行不可见；trade_date 等值查 33/1,246 个交易日
#   截面全空。CHECKPOINT / ANALYZE / VACUUM / force_checkpoint 全部无效，也**不是**
#   索引损坏（EXPLAIN 全是 SEQ_SCAN）。当时的止血手段是 get_connection() 里的
#   `SET disabled_optimizers='filter_pushdown'`（库级全局，新连接自动继承）。
#
# ⚠️ **2026-11-24 起该止血开关已移除**（A/B 实测：原生连接丢行 0/400，带开关同样
#    0/400 但慢 3.3 倍 ⇒ 开关已无保护价值）。本哨兵**保留**，用于监测该故障是否复发；
#    一旦复发，先跑 tools/check_db_integrity.py 定位，再决定是否重新加回开关。
#    🔴 若把开关重新加回，本哨兵会**恒判健康**（用止血后的连接去测止血有没有必要），
#    属于自我掩盖 —— 加回开关前必须先确认本哨兵能报红。
#
# 哨兵原理：对同一列值做「等值查」与「范围查 >= v AND <= v」对照，两者必须相等；
# 范围查是基准真值（不走等值下推）。等值查少行即为故障复发。
# ⚠️ 必须同时覆盖 symbol 与 trade_date —— 当初 QA 断言「trade_date 不受影响」
#    已被实测证伪，只查 symbol 会漏判。
_INTEGRITY_COLUMNS = ("symbol", "trade_date")


def _db_size_info(conn) -> dict:
    """读 PRAGMA database_size 的块信息（失败时各字段为 None）。

    free_pct 偏高说明文件里有死块 → 可跑 tools/compact_duckdb.py 收缩。
    """
    empty = {"total_blocks": None, "used_blocks": None,
             "free_blocks": None, "free_pct": None}
    try:
        df = conn.execute("PRAGMA database_size").df()
    except Exception:
        return empty
    if df is None or df.empty:
        return empty

    def _int(name):
        if name not in df.columns:
            return None
        try:
            v = df.iloc[0][name]
            return int(v) if v is not None and pd.notna(v) else None
        except Exception:
            return None

    total = _int("total_blocks")
    used = _int("used_blocks")
    free = _int("free_blocks")
    free_pct = round(free / total * 100.0, 2) if (total and free is not None) else None
    return {"total_blocks": total, "used_blocks": used,
            "free_blocks": free, "free_pct": free_pct}


def _sample_distinct(conn, column: str, n: int) -> list:
    """取 column 的去重值后抽样（固定种子 → 结果可复现；不足 n 则全取）。

    column 只允许 _INTEGRITY_COLUMNS 中的值（调用方保证，避免 SQL 注入）。
    """
    if column not in _INTEGRITY_COLUMNS:
        raise ValueError(f"unsupported column: {column!r}")
    values = [r[0] for r in conn.execute(
        f"SELECT DISTINCT {column} FROM daily_kline ORDER BY {column}").fetchall()]
    if n >= len(values):
        return values
    import random
    picked = random.Random(20260919).sample(values, n)
    return sorted(picked, key=lambda v: str(v))


def check_index_integrity(sample: int = 200) -> dict:
    """常驻哨兵：检测 DuckDB「等值查静默丢行」故障是否复发（只读，不改库）。

    对 daily_kline 的 symbol 与 trade_date 各抽样 ``sample`` 个值，逐个做
    等值查 vs 范围查（``>= v AND <= v``）对照。范围查是基准真值；等值查少行
    即为故障复发（见模块内故障背景注释）。

    参数:
        sample: 每列抽样个数，默认 200。

    返回 dict:
        ok             : 是否全部一致（True = 健康）
        checked_symbols: 实际抽到的 symbol 个数
        checked_dates  : 实际抽到的 trade_date 个数
        bad_symbols    : [{"value":.., "eq":.., "range":..}, ...] 不一致的 symbol
        bad_dates      : 同上，trade_date
        total_rows     : daily_kline 总行数
        db_size        : {"total_blocks","used_blocks","free_blocks","free_pct"}
        checked_at     : ISO 时间戳

    注意：**不要在 get_connection() / 启动路径里调用**（抽样有一定开销），
    应作为周期性任务（见 tools/check_db_integrity.py）运行。
    """
    from datetime import datetime as _dt
    result = {
        "ok": True,
        "checked_symbols": 0,
        "checked_dates": 0,
        "bad_symbols": [],
        "bad_dates": [],
        "total_rows": 0,
        "db_size": {"total_blocks": None, "used_blocks": None,
                    "free_blocks": None, "free_pct": None},
        "checked_at": _dt.now().isoformat(timespec="seconds"),
    }
    conn = get_connection(read_only=True)
    try:
        if not _table_exists(conn, "daily_kline"):
            return result
        result["total_rows"] = int(
            conn.execute("SELECT count(*) FROM daily_kline").fetchone()[0])
        result["db_size"] = _db_size_info(conn)

        for column, bad_key, cnt_key in (
                ("symbol", "bad_symbols", "checked_symbols"),
                ("trade_date", "bad_dates", "checked_dates")):
            values = _sample_distinct(conn, column, sample)
            result[cnt_key] = len(values)
            for v in values:
                eq = int(conn.execute(
                    f"SELECT count(*) FROM daily_kline WHERE {column} = ?",
                    [v]).fetchone()[0])
                rng = int(conn.execute(
                    f"SELECT count(*) FROM daily_kline "
                    f"WHERE {column} >= ? AND {column} <= ?", [v, v]).fetchone()[0])
                if eq != rng:
                    # 等值查少行 → filter_pushdown 下推丢行（故障复发）
                    result[bad_key].append({"value": str(v), "eq": eq, "range": rng})

        result["ok"] = not result["bad_symbols"] and not result["bad_dates"]
        return result
    finally:
        conn.close()
