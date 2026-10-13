# 8 张空表逐张定性审计（M5-D）

> 日期：2026-09-28 · 执行：Lead（齐活林）直查 · 性质：**只读审计，未删表、未改代码**
> 前置登记：`docs/roadmap_2026-09-25.md` #10 · 用户原则：**优先不删表**

---

## TL;DR

库 `data_cache/stock_system.duckdb` 共 **21 张表 / 13 非空 / 8 空**。8 张空表的 DDL 全部存在（均在 `data/database.py`），**且全部有写入代码、全部有一级调用点**。所以"建了没铺"不成立 —— 断层在**更上层**。

| 表 | 写入器 | 接线到哪 | 判定 | 建议处置 |
|---|---|---|---|---|
| `margin_data` | `insert_margin_data` (`database.py:2218`) | `tab12_northbound.py:267`（UI） | 🔴 **C — 接口名漂移，根因已确定** | **补接线**（改 2 处函数名） |
| `zt_pool_daily` | `insert_zt_pool` (`database.py:2127`) | `scheduler.py:202`（**死路**）+ `tab9_lhb.py:179` | 🟠 **A — 唯一非 UI 入口未启用** | 补接线 或 明确降级为 UI 按需 |
| `financial_data` | `insert_financial_data` (`database.py:2068`) | `scheduler.py:242`（**死路**）+ `tab13_fundamental.py:71` | 🟠 **A — 同上** | 同上 |
| `industry_spot` | `insert_industry_spot` (`database.py:1941`) | `industry.py:87` → `tab14_industry.py:19`（UI） | ⏳ **存疑**（见 §3） | 待定 |
| `industry_stocks` | `insert_industry_stocks` (`database.py:1999`) | `industry.py:245` → `tab14_industry.py:480`（UI） | ⏳ **存疑** | 待定 |
| `lhb_daily` | `insert_lhb_daily` (`database.py:2176`) | `lhb.py:240` → `tab9_lhb.py:54`（UI） | ⏳ **存疑** | 待定 |
| `stock_profitability` | `insert_stock_profitability` (`database.py:2315`) | `screener.py:594` → `tab_screener.py:425`（UI） | ⏳ **存疑** | 待定 |
| `stock_news` | `insert_stock_news` (`database.py:2366`) | `sentiment.py:141` → `tab_ai.py:215`（UI） | ⏳ **存疑** | 待定 |

**计数：C × 1 · A × 2 · 存疑 × 5 · B（设计即预留）× 0。**

---

## 1. 跨表共性根因

三条，按影响面排序：

### 根因① 每日计划任务与"选股工作流"是两套互不相通的链路 🔴
`StockSystemDailySync.xml`（每日 18:00）→ `sync_daily.bat --scheduled` → **只跑 4 步**：

```
(1) python -m data.sync --source tdx
(2) python -m data.sync --source akshare -n 3 --skip-closed
(3) python tools\refresh_qfq.py
(4) python tools\record_daily_signals.py
```

**它根本不调用 `scheduler.py`。** 而 `zt_pool_daily` / `financial_data` 的**唯一调度侧入口**就在 `scheduler.run_daily_workflow()`（`:202` / `:242`）。

而 `run_daily_workflow()` 只被 `scheduler.py:308`（`run_now`）与 `scheduler.py:362`（`start_scheduler`）调用；`start_scheduler()` 只由 `ui/sidebar.py:328` 的侧栏开关触发，且其**第一行**就是：

```python
# scheduler.py:284
if not cfg["enabled"]:
    return None
```

🔴 **实测：`data_cache/_scheduler_config.json` 文件不存在** → 取默认值 → `enabled=False` → **`run_daily_workflow()` 在本机从未运行过**。

佐证（缓存文件时间戳，均已停更）：

| 缓存 | 最后更新 | 距今 |
|---|---|---|
| `_zt_pool_cache.csv` | 2026-06-26 | ~3 个月 |
| `_lhb_daily_*.csv` | 2026-06-26 | ~3 个月 |
| `_profit_cache.csv` | 2026-08-27 | ~1 个月 |
| `northbound_flow.csv` | 2026-06-26 | ~3 个月 |
| `logs/sync_daily.log` | **2026-09-27** | **在跑** |

→ **每日常规同步正常，但它只覆盖 K 线/复权/信号；这 8 张表全在覆盖范围之外。**

### 根因② akshare 接口名漂移（唯一一个"确定性 bug"）🔴
`data/margin.py` 调用的 `ak.stock_margin_sse_daily()` / `ak.stock_margin_szse_daily()`（`:29` / `:71`）
**在已装的 akshare 1.18.64 中不存在**（实测 `AttributeError`）。

正确接口名是 **`stock_margin_sse`** / **`stock_margin_szse`**（无 `_daily` 后缀，已在 `dir(ak)` 中确认）。

致命之处在于**提前返回**：`get_margin_market()`（`margin.py:136-140`）在两个 fetch 都失败时：

```python
if not pieces:
    cached = get_margin_data_db(n_days=200)
    if not cached.empty:
        return cached
    return pd.DataFrame()          # ← 第 140 行：在写入（第 169-175 行）之前就返回了
```

→ **API 失败时连"尝试写入"都不会发生**，表永远是空的，且**上层完全无感知**（`except: pass` 静默）。

### 根因③ 其余数据模块的 `ak.*` 接口名全部有效 —— 所以那 5 张的成因不同
对 `zt_pool.py` / `lhb.py` / `industry.py` / `fundamental.py` / `screener.py` 里**每一处** `ak.<name>` 调用做了 `dir(ak)` 存在性校验：

| 模块 | 校验结果 |
|---|---|
| `data/zt_pool.py` | `stock_zt_pool_em` / `_strong_em` / `_zbgc_em` / `_previous_em` 全部 ✅ |
| `data/lhb.py` | `stock_lhb_detail_daily_sina` / `_ggtj_sina` / `_jgmx_sina` 全部 ✅ |
| `data/industry.py` | `stock_board_industry_name_ths` / `_index_ths` / `_summary_ths` / `stock_fund_flow_industry` 全部 ✅ |
| `data/fundamental.py` | `stock_financial_abstract` ✅ |
| `data/screener.py` | `stock_industry_clf_hist_sw` / `stock_yjbb_em` ✅ |
| `data/sentiment.py` | **无任何 `ak.*` 调用**（走别的通道，待查） |
| `data/northbound.py`（对照） | `stock_hsgt_fund_flow_summary_em` ✅ |

→ 这 5 张的成因**不是**接口名漂移，需按 §3 逐张继续（最可能是：上游返回空 / tab 缓存守门短路 / 该 tab 实际未被访问）。

---

## 2. 对照组：`northbound_flow` 凭什么有 2725 行

同属"外部数据落库表"，同样只由 UI 触发，但它是**非空**的。差异点：

| 维度 | `northbound_flow`（成） | `margin_data`（败） |
|---|---|---|
| 入口 | `tab12_northbound.py:20 _load_northbound_flow()` → `:89 render()` | `tab12_northbound.py:267` → 同页 |
| 数据源 | 东方财富 `datacenter-web` **直连 HTTP**（`northbound.py:44-72`），不依赖 akshare 函数名 | akshare **函数名硬编码** |
| 接口有效性 | ✅ 实测存在 | 🔴 实测不存在 |
| 失败时行为 | `except:` → 回落 **CSV 缓存**（`_load_nb_cache`），仍返回数据 | 提前 `return pd.DataFrame()`，**且跳过写入** |
| DB 优先策略 | **无新鲜度守门**，DB 空即走 API 并写库 | 有 `is_margin_cached(today)` 守门 |

→ 结论：**它成是因为"不依赖易漂移的 akshare 名字"且"失败时有兜底仍走到写入"**。这正好反向印证了根因②。

---

## 3. 待查项（"存疑"5 张的下一步）

这 5 张的**静态链路是通的**（UI 触发 → 调用 fetch → fetch 内有 insert），但仍为空，可能是下列三种之一，**静态分析无法区分**，需要动态验证：

1. **上游返回空**：接口存在但当前取不到数据（限流/字段变更/返回空表）。
   - 实测线索：`ak.stock_zt_pool_em(date='20260925')` 返回 **`(0, 0)`** —— 接口在，但**给不出数据**。
2. **被缓存守门短路**：如 `is_industry_stocks_cached()` / `is_profitability_fresh()` 判断为"已缓存"→ 直接返回缓存 → 不触发 insert。
3. **该 tab 实际未被访问**：8 张表里有 5 张的**唯一入口是用户点开某个 tab**；不点就不会填。

**建议的验证方式（未执行，需授权）**：逐张直接调用其 fetch 函数（如 `data.industry.fetch_industry_spot()`），观察 (a) 是否返回非空、(b) 表行数是否从 0 变正。这会**真实写库**，故先不擅自执行。

---

## 4. 处置建议（只建议，不执行）

| 档 | 适用 | 具体 |
|---|---|---|
| **补接线（高优先）** | `margin_data` | 把 `margin.py:29/:71` 的 `stock_margin_sse_daily` / `stock_margin_szse_daily` 改为 `stock_margin_sse` / `stock_margin_szse`；并考虑把 `:136-140` 的提前返回改为"失败也留痕"（至少 `logging`，别静默） |
| **补接线（中优先）** | `zt_pool_daily` `financial_data` | 二选一：① 把这两步并入 `sync_daily.bat`（脱离易失的 in-app 调度器）；② 明确接受"仅 UI 按需"，那就把它们从 `scheduler.run_daily_workflow` 的期待中摘出来，避免"以为在跑" |
| **保留预留 + UI 标注** | 5 张存疑表 | 先按 §3 动态验证定性，再决定；**不建议现在删任何表** |

⚠️ **不建议删表的理由**：8 张表的 DDL、写入器、读取器（`get_*_db()` 一族）**全部齐备**，属"半成品功能"而非"死代码"；一旦接口/入口修好即可用。删除的收益（释放空间）极小 —— 8 张空表占用为 0 字节。

---

## 5. 本次审计的方法与可复现证据

- 全链追踪：自写 AST 脚本，从 `INSERT INTO <table>` 定位写入函数 → 全仓反向 BFS 追调用者至入口（`app.py` / `main.py` / `scheduler.py` / `warmup.py`）。
- 入口核验：直接读 `sync_daily.bat`（注意 GBK+CRLF）、`StockSystemDailySync.xml`（UTF-16LE）、`scheduler.py:277-308`、`ui/sidebar.py:312-329`。
- 接口核验：`dir(akshare)` 逐名比对 + 真实调用（`AttributeError` 捕获）。
- 状态核验：`duckdb.connect(read_only=False)` 成功 → `information_schema` 取行数；`data_cache/_scheduler_config.json` 存在性；缓存文件 mtime。

**未执行**：任何写库操作、任何 `.py` 修改、任何删表。

---

## 6. 后记（2026-09-28 16:5x，M5-D 动态验证 + 修复落地后补写）

本节**推翻/修正**上文两处判断，勿只读正文。

### 6.1 修正 §1 根因②：正确接口名不是 `stock_margin_sse` / `stock_margin_szse`

实际采用 **`ak.macro_china_market_margin_sh()` / `ak.macro_china_market_margin_sz()`**（提交 `ebc6e9d`）。理由（4 个候选逐一实测）：

| 候选 | 实测行为 | 判定 |
|---|---|---|
| `stock_margin_sse` | 需 `start_date/end_date`，**默认窗口截到 `20230922`** | ❌ 拿不到近期 |
| `stock_margin_szse` | 只收单日期、**只返 1 行**、**无日期列** | ❌ 无法批量 |
| `macro_china_market_margin_sh` | 零参数、全历史 **4003** 行、单位「元」 | ✅ 采用 |
| `macro_china_market_margin_sz` | 零参数、全历史 **3805** 行、单位「元」 | ✅ 采用 |

→ 教训：「接口名漂移」的修复不能停在"`dir(ak)` 里能找到名字"，**必须试用其签名与默认窗口**（同名不同签名的坑）。

### 6.2 修正 §3：**"上游返回空"被全部否证**

动态验证（授权写库）结论：**7 张表全部不是"上游返回空"，也不是"缓存守门短路"** —— 上游都返回了数据，是 `insert_*` 写库失败，且**都被 `except: pass` 吞掉**（所以"静默"是共性，不是 margin 独有）。

| 表 | 上游形状 | 写库失败原因 |
|---|---|---|
| `industry_spot` | `[90, 12]` | `table industry_spot has 8 columns but 4 values were supplied`（位置插入，只传了 4 列） |
| `industry_stocks` | `[100, 14]` | `has 4 columns but 3 values were supplied`（同上） |
| `financial_data` | dict（含 `roe=5.22` / `eps=1.24`） | `has 17 columns but 13 values were supplied`（同上） |
| `lhb_daily` | `[63, …]` | 上游 `get_lhb_daily` 抛 `RuntimeError: ... '股票代码'`（间歇缺列）+ `has 16 columns but 8 values were supplied` |
| `stock_news` | `[50, 6]` | `has 6 columns but 4 values were supplied`（同上） |
| `stock_profitability` | `[11448, 4]` | `ConstraintException: NOT NULL constraint failed: stock_profitability.symbol`（上游列名非 `symbol`） |
| `zt_pool_daily` | `[33, 15]` | `ConstraintException: NOT NULL constraint failed: zt_pool_daily.symbol`（同上） |

⚠️ 注意：`insert_zt_pool`（`database.py:2127`）与 `insert_stock_profitability`（`:2328`）**本来就是显式列名**（`insert_cols = [c for c in df.columns if c in existing_cols]`）—— 它们的病是**上游列名不是 `symbol`**，不是位置插入。→ **修法分两族，不能一招通吃**。

### 6.3 §1 根因①仍在，且是**独立于写库缺陷**的第二层问题

修好写库代码 ≠ 表会被填满：`zt_pool_daily` / `financial_data` 的**唯一调度侧入口**仍是 `scheduler.run_daily_workflow()`，而它在本机**从未运行过**（`data_cache/_scheduler_config.json` 不存在 → `enabled=False`）。→ 属**接线问题**，与写库正确性正交，需单独决策（并入 `sync_daily.bat` 或明确降级为 UI 按需）。

> 🔧 **2026-10-13 补注（路径口径更正）**：上面那句「`data_cache/_scheduler_config.json` 不存在」**当时是巧合成立** —— `scheduler.py:22` 有 bug（`Path(__file__).parent.parent` 在**仓库根**文件上多爬一层），该常量实际指向**仓库外的 `D:\data_cache`**，而那个目录当时也是**空的**（`_scheduler_config.json` 同样从未写入）。**结论不变**（调度器确未运行，2026-10-13 实测 `D:\data_cache` 为空），但真实查找路径是 `D:\data_cache` 而非本仓库的 `data_cache/`。已修（改为复用 `config.DATA_DIR`，单一事实来源）+ 加守卫 `tests/test_root_level_script_paths.py`；`D:\data_cache` 空目录已清理。

### 6.4 `margin_data` 结果

`margin_data`：**0 → 4006 行**（2010-03-31 → 2026-09-24，`market='merged'`，`net_margin` 全 NULL）。Lead 独立做**单位级交叉验证**：沪+深逐字段求和与落库值**精确相等**（融资余额 1,331,841,736,225 + 1,267,668,848,808 = 2,599,510,585,033），确认无重复计数。⚠️ 残留瑕疵：近年深交所上游不再提供「融券卖出量/余量」，`short_sell` 在 merged 口径下**实为沪市单市值**。

### 6.5 计数更新

**C × 1 ✅ 已修（`ebc6e9d`）· 同族写库缺陷 × 7（= 原"A × 2" + "存疑 × 5"，两族合并）· 接线缺陷 × 1（根因①，未修）· B（设计预留）× 0。**
