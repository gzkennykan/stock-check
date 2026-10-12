# 北向「市场汇总」治本方案 —— `northbound_summary` 独立表

> 立项日期：2026-10-12 ｜ 状态：**待授权** ｜ 关联：`8e639aa`（列契约铁律）、`2d067de`（接线修复）、`e18d569`（静默 rename 批次 2）

## 1. 一句话根因

`fetch_northbound_summary()` **把两个互不相干的实体塞进了同一个函数**：DB 分支读的是「北向**每日总成交额**」（单行/日），API 分支读的是「沪深港通**当日市场汇总**」（4 行/日）。两者**没有任何一列可以互相推导**，所以「把列名统一一下」**治不了本**——只能把实体拆开。

## 2. 证据链（全部实测，非推断）

| # | 事实 | 证据 |
|---|---|---|
| E1 | 上游汇总 = **4 行 × 13 列**，唯一键 = **(交易日, 板块)** | `ak.stock_hsgt_fund_flow_summary_em()` 实调：`shape=(4,13)`；`unique(['交易日','板块'])=0 dup`；`unique(['交易日','类型'])=2 dup`；`unique(['交易日','资金方向'])=2 dup` |
| E2 | 上游列集 = `交易日/类型/板块/资金方向/交易状态/成交净买额/资金净流入/当日资金余额/上涨数/持平数/下跌数/相关指数/指数涨跌幅` | 同上，`columns` 实测 |
| E3 | 上游取值域：`类型∈{沪港通,深港通}`、`板块∈{沪股通,深股通,港股通(沪),港股通(深)}`、`资金方向∈{北向,南向}` | 同上，`set()` 实测 |
| E4 | DB 分支 = **1 行 × 9 列全英文** | `get_northbound_flow_db(n_days=1)` 实测：`shape=(1,9)`，列 `trade_date,total_buy,total_sell,net_flow,sh_buy,sh_sell,sz_buy,sz_sell,updated_at`，值 `trade_date=2026-10-12, total_buy=2480.2319`，其余全 NaN |
| E5 | `northbound_flow` DDL **物理上无法表示** E2 的任何汇总字段 | `data/database.py:529-539`：PK=`trade_date`，仅 8 个业务列，无 类型/板块/资金方向/交易状态/上涨数/持平数/下跌数/相关指数/指数涨跌幅 |
| E6 | 🔴 **API 分支是死代码** | `data/northbound.py:220-222`：`if not cached.empty: return cached`。表有 2765 行且 `LIMIT 1` ⇒ **永远非空 ⇒ 永远命中 DB 分支**。（`2d067de` 只修了 `fetch_northbound_flow` 的同型自锁，**漏了这里**） |
| E7 | 🔴 `_summary_rows_for_db` 落 `northbound_flow.net_flow` 是**死路径** | `data/database.py:3148-3151`：`insert_northbound_flow` 先按 `trade_date` 去重**跳过已存在日期**；而 E4 证明该日期已被 `fetch_northbound_flow` 写入 ⇒ 汇总路径**必然被跳过**。`data/northbound.py:234-244` 的 `has_net` 守卫正是为掩盖这一冲突而加 |
| E8 | 表内 5 个业务列（`total_sell/sh_buy/sh_sell/sz_buy/sz_sell`）**恒为 NULL** | E4 实测；上游 `RPT_MUTUAL_DEAL_HISTORY` 只返回 `DEAL_AMT`（`data/northbound.py:91`） |

### 当前用户可见后果
UI「📋 市场汇总」显示的是 **1 行英文列头**的成交额记录，而不是当日沪股通/深股通汇总。（`e18d569` 已把它从「静默」改成「可见」——tolerant + `st.caption` 提示——但内容仍然是错的。）

## 3. 方案 A（推荐）：新增 `northbound_summary` 表，物理隔离

### 3.1 为什么是「物理隔离」而不是「扩表」
1. **语义不可合并**：`northbound_flow` 是「日总成交额」，`northbound_summary` 是「当日分板块汇总」。硬扩 `northbound_flow` 会把 PK 从 `trade_date` 改成 `(trade_date, board)`，**2765 行存量全部要迁移**，且会污染 Tab1 走势图的取数语义。
2. **本仓已有先例并已裁定**：资金流双源 `fund_flow_daily` ↔ `fund_flow_daily_em` 就是「**物理隔离、严禁拼接**」（`docs/fund_flow_backfill_runbook.md`）。本方案沿用同一原则。
3. **落库 = 唯一能避免「被动式入库」重演的方式**（TECH_NOTES §9 的教训：不落库的表必然静默变旧）。若不走本方案而改成「summary 只读 API」，则东财不可达时该页永久空白，且历史无从审计。

### 3.2 表 DDL（`data/database.py::_ensure_tables` 追加）

**表内保持英文物理列名**（与全库一致）；中文业务列名只在**领域层返回前**归一（`8e639aa` 铁律）。

```sql
CREATE TABLE IF NOT EXISTS northbound_summary (
    trade_date    DATE        NOT NULL,   -- 交易日
    board         VARCHAR(20) NOT NULL,   -- 板块：沪股通/深股通/港股通(沪)/港股通(深)
    channel       VARCHAR(20),            -- 类型：沪港通/深港通
    direction     VARCHAR(10),            -- 资金方向：北向/南向
    status_code   INTEGER,                -- 交易状态
    net_buy       DOUBLE,                 -- 成交净买额(亿元)
    net_inflow    DOUBLE,                 -- 资金净流入(亿元)
    balance       DOUBLE,                 -- 当日资金余额(亿元)
    up_count      INTEGER,                -- 上涨数
    flat_count    INTEGER,                -- 持平数
    down_count    INTEGER,                -- 下跌数
    related_index VARCHAR(20),            -- 相关指数
    index_pct     DOUBLE,                 -- 指数涨跌幅(%)
    updated_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (trade_date, board)
)
```

**PK 依据 E1**（`(交易日,板块)` dup=0）；带 `drop_duplicates(subset=["trade_date","board"])` 兜底（万一上游未来改版）。

### 3.3 改动清单（5 个文件 + 1 个新测试）

#### ① `data/database.py`
- `_ensure_tables`：追加 3.2 的 DDL（`CREATE TABLE IF NOT EXISTS`，幂等，无需迁移脚本）。
- **新增 `insert_northbound_summary(df) -> int`**：
  - 入参 = **物理列** df（中文→物理的映射由领域层做，与 `insert_stock_profitability` 的分工一致）；
  - 🔴 **先 `DELETE FROM northbound_summary WHERE trade_date IN (SELECT DISTINCT trade_date FROM write_df)`，再写**（铁律 12：`INSERT OR REPLACE` 不删被挤出窗口的旧成员 ⇒ 完整替换必须显式 DELETE）；
  - 复用 `_explicit_insert(conn, "northbound_summary", df, ("trade_date", "board"))`（已具备「按列名 + NOT NULL 强校验 + 缺列响亮失败」）。
- **新增 `get_northbound_summary_db() -> pd.DataFrame`**：
  ```sql
  SELECT * FROM northbound_summary
  WHERE trade_date = (SELECT MAX(trade_date) FROM northbound_summary)
  ORDER BY board
  ```
  语义显式 = 「最新交易日的全部板块行」，**不用 `LIMIT n_days`**（旧 `n_days=1` 的「行数 vs 天数」歧义正是 E6/E7 的温床之一）。
- 保留 `get_northbound_flow_db` / `insert_northbound_flow` **不动**（Tab1 继续用）。

#### ② `data/northbound.py`
- 重定义映射常量（**沿用原名，换目标表**）：
  ```python
  _SUMMARY_COLUMNS = ("交易日","类型","板块","资金方向","交易状态","成交净买额",
                      "资金净流入","当日资金余额","上涨数","持平数","下跌数",
                      "相关指数","指数涨跌幅")          # 业务规范列集（= akshare 原始列名）
  _SUMMARY_TO_DB = {"交易日":"trade_date","类型":"channel","板块":"board",
                    "资金方向":"direction","交易状态":"status_code",
                    "成交净买额":"net_buy","资金净流入":"net_inflow",
                    "当日资金余额":"balance","上涨数":"up_count","持平数":"flat_count",
                    "下跌数":"down_count","相关指数":"related_index","指数涨跌幅":"index_pct"}
  _SUMMARY_REQUIRED_COLUMNS = ("交易日","板块")          # = PK 两列
  ```
- **`_summary_rows_for_db(df)` 改造**（同名，改为服务新表）：
  - 缺 `_SUMMARY_REQUIRED_COLUMNS` → **`ValueError` 响亮失败**；
  - 🔴 **必须显式断言 `set(_SUMMARY_TO_DB.values()) ⊆ set(rows.columns)`** —— 因为 `_explicit_insert:2215` 的 `insert_cols = [c for c in df.columns if c in table_cols]` 会**静默丢弃**表里没有的列，不显式断言就又是一处「同族静默丢列」；
  - `drop_duplicates(subset=["trade_date","board"])`；
  - 返回**物理列** df。
- **新增 `_db_rows_to_summary(rows) -> pd.DataFrame`（领域层归一，`8e639aa` 铁律）**：物理列 → 中文业务列，并按 `_SUMMARY_COLUMNS` 定序；缺列即抛错。
- **重写 `fetch_northbound_summary()`**（对齐 `fetch_northbound_flow:51-76` 的三段式，**修掉 E6 的自锁**）：
  ```python
  # 1) DB 优先 —— 必须同时满足 ① 未强制刷新 ② 非空 ③ DB 最新日 >= 库内最新交易日
  #    任一不满足 → 继续走 API 自愈（不得「非空即 return」）
  # 2) API 拉取 → 落库（按列名映射；缺列/写库失败：可见但不影响返回）
  # 3) 都失败 → 回落 CSV 缓存 / 空表（现状是 raise 后被 UI 吞成空表，需显式化）
  ```
  返回**已归一为中文列**的 df（两条分支都必须归一 —— 这是 3.4 的契约锁要求）。
- 🔴 **删除 `northbound.py:234-244` 的 `has_net` 守卫与对 `insert_northbound_flow` 的调用**（E7 证明是死路径，且注释本身在描述一个**由表结构冲突造成的伪问题**）。`northbound_flow.net_flow` 从此无人写入（见 §6）。

#### ③ `tabs/tab12_northbound.py`（Tab 2）
- `rename_tolerant` → **`rename_strict`**（两支终于等价，`e18d569` 的临时保护可撤）。
- 删掉 `_missing_cols` 的 `st.caption` 提示与那段「待专项修复」注释（问题已解）。
- ⚠️ **语义修正（顺手，1 行）**：现在标题写「当日**北向**资金市场汇总」，但 E3 表明上游 4 行里含 **2 行南向（港股通）**。建议标题改为「沪深港通当日资金汇总」并保留 `资金方向` 列（诚实且信息更全）；若要严格只显示北向，则加 `display = display[display["资金方向"] == "北向"]` 并同步改 `st.caption`。

#### ④ `tools/sync_market_extras.py`
- 新增 `RefreshItem("northbound_summary", "northbound_summary", "trade_date", ("insert_northbound_summary",), _run_northbound_summary, aliases=("northbound_summary",))`，
  与现有 northbound 项并列（这样每个交易日的 18:00 自动补齐，且天然满足 §3.3⑤ 的新鲜度）。
- `_run_northbound_summary()` = `m.fetch_northbound_summary(force_refresh=True)`（与 `_run_northbound` 同构）。
- ⚠️ 该工具的**导入白名单**（`sync_market_extras.py:62` 附近列出 `"insert_northbound_flow"` 等）需同步加 `"insert_northbound_summary"`，否则「接线审计」会判定未接线。

#### ⑤ `tools/check_data_freshness.py`（可选，建议做）
- `TABLE_SPECS` 加 `TableSpec("northbound_summary","trade_date", CATEGORY_DAILY, _MAX_LAG_CORE, "北向市场汇总")` → 23 表 → **24 表**。
- 因为 ④ 会每交易日刷新它，所以**可以**放进报警类（不会像 `industry_spot` 那样把退出码钉死）。

### 3.4 守卫（本方案的**核心交付**，没有它就不算治本）

新文件 **`tests/test_northbound_summary.py`**（双路守卫，`8e639aa` 铁律「空 DB / 有 DB 两条路都要测」）：

| 用例 | 锁住的缺陷 |
|---|---|
| `test_branches_have_identical_columns` 🔴**核心** | 同一份数据的 **DB 分支**与 **API 分支**返回 `list(df.columns)` **逐字相等**。这是唯一能防「两支漂移」的锁；E6 之前就是靠它缺失而存活 |
| `test_stale_db_falls_back_to_api` | 新鲜度判据存在（变异点：去掉 → 必须红） |
| `test_fresh_db_skips_api` | 新鲜时**不调** API（`monkeypatch` 计数 == 0） |
| `test_missing_board_raises` | `insert_northbound_summary` 缺 PK 列 → `ValueError` |
| `test_missing_optional_col_is_not_silently_dropped` | `_summary_rows_for_db` 缺非 PK 列 → **不是静默丢弃**（`utils.rename_strict` 同族要求） |
| `test_replace_is_set_equal` | 二次写 → `(trade_date, board)` **集合**不变（铁律 12：比对集合而非行数） |
| `test_ui_mapping_keys_subset_of_canonical` | `tab12` Tab2 的 rename 键 ⊆ `_SUMMARY_COLUMNS`（UI 与上游契约锁死） |

**变异验证 3 组**（改实现 → 必须变红 → 按字节还原并比对哈希）：
- MUT-1 `_db_rows_to_summary` 去掉归一（直接返回物理列）→ 契约锁红；
- MUT-2 去掉新鲜度判据（回到「非空即 return」）→ stale 用例红；
- MUT-3 `_summary_rows_for_db` 改成「只保留表列」（静默丢弃）→ 缺列用例红。

**既有测试的迁移**：`tests/test_northbound_refresh.py:203-267` 有 3 个用例专门测「汇总 → `insert_northbound_flow`」，E7 证明其前提已废 → 需改写为「汇总 → `insert_northbound_summary`」。`tests/test_northbound_units.py` 只管 `fetch_northbound_flow`，不动。

### 3.5 验收（看得见的效果）

1. UI「📋 市场汇总」显示 **4 行中文列头**（板块 / 资金方向 / 成交净买额(亿) / 上涨数 / 相关指数 …），不再是 1 行英文。
2. **断网**时该页仍显示上一交易日汇总（DB 分支），且**不报错**。
3. 断网 **且** DB 陈旧 → 明确提示原因，不静默空白。
4. `(7) sync_market_extras` 输出新增 `northbound_summary | pre=… | post=… | written=4 | OK`；二次运行 `SKIP`（幂等）。
5. `(8) 巡检` 24 表全绿（或仅 `stock_news` 超期，见 §5）。

### 3.6 风险与边界

| 风险 | 处置 |
|---|---|
| 首次落库需**库未被应用独占** | 不阻塞：应用开着时 DB 分支空 → 走 API → 页面**仍显示正确数据**，只是没落库（有 print 告警）。首个自然落库窗口 = 下一个交易日 18:00 |
| 上游只有**当日**数据（无法回补历史） | 表天然只向前累积；UI 只展示当日，无影响。历史累积是 §7 的额外收益 |
| `stock_hsgt_fund_flow_summary_em` 属东财系，可能不可达 | 有 DB 兜底 + CSV 回落；这正是本方案相对「只读 API」的价值 |
| 新表进入 `--pk-probe` 覆盖范围 | 自动纳入（该工具按 PK 自动枚举）→ 是收益，无需登记 |

## 4. 方案 B（不推荐，列出以便对比）

`fetch_northbound_summary()` **只保留 API**（+ CSV 回落），DB 分支删除；`northbound_flow` 只服务 Tab1。

- 成本：约 1/3（不建表、不写 insert/get、不动 sync 链）。
- 代价：① 东财不可达 → 该页**永久空白**（已知发生过）；② 不落库 ⇒ 无从审计、无从做历史对比，**正是 TECH_NOTES §9 记录的「被动式入库导致静默变旧」教训**；③ UI 仍要处理「API 不通」的空态，等于把复杂度从取数层推给展示层。

## 5. 同批建议修的 2 个小项（独立于本方案）

1. 🔴 **套件当前是红的**：`tests/test_data_freshness.py::test_live_db_base_date_is_last_trading_day` 断言 `northbound_flow["status"] == "stale"`，但该表 2026-10-12 已被正常刷新（lag=0/`ok`）⇒ **必失败**。改法：断言「lag 与状态**自洽**」（`lag > max_lag ⟺ stale`），或改对另一张确实停更的表断言。
2. 🔴 **`(8)` 退出码已失去区分度**：本次 `stock_news lag=3 > 阈值 2` ⇒ 退出码恒为 **4**。也就是说「退出码 4」现在**不再表示有新问题**。（另：`stock_news` 停更在 09-30，与待办「W2 误写的 2 行 `stock_news`」相关。）

## 6. 明确**不**纳入本轮（登记备查）

- `northbound_flow.net_flow` 变成死列（恒 NULL）；`total_sell`/`sh_buy`/`sh_sell`/`sz_buy`/`sz_sell` 本就恒 NULL（E8）。⇒ 该表实际只有 `trade_date` + `total_buy` 有值。**要不要瘦身是另一个议题。**
- `insert_northbound_flow` 的 `SELECT trade_date` 全表回内存 + 不做 UPSERT（待办 ⑧）。
- `(3.5)` 之后 `data/factors.py` 等仍**零引用** `northbound_flow`（北向从未进选股链路，TECH_NOTES §8.8）。

## 7. 顺带收益（说明为什么值得建表）

落库后即可积累 `(交易日, 板块)` 粒度的**上涨数/下跌数/相关指数** → 未来可算「沪深港通标的**市场宽度**」指标，这是目前库内**没有**的因子族。不落库则这条线永远开不了。
