# 接线完整性审计（Wiring Audit / **M0**）设计

> 日期：2026-09-25　范围：`D:\stock_system re`　作者：software-architect（**只读角色，本文件只设计、不写码**）
> 定位：本主线即 team-lead 矩阵中的 **D**，命名为 **M0** —— 它是**探测器**，与 M1–M4 独立，先于 M5（清理）落地。
> 所有「实证」均带 `file:line` 或库内实测数字（Python312 只读连库核对）。不确定处标「待核实」。

---

## 0. 问题陈述：本项目反复栽在同一件事上——「建好了，没接上」

| 形态 | 实证（我复核） | 对应检测项 |
|---|---|---|
| 建了表**没写过** | 21 张表中 **8 张 0 行**；`industry_stocks` 0 行而 `neutralize.py:29-31` 自述行业取自实时快照 | WA-1 |
| 建了函数**没调过** | `screener.py:290 screen_stocks`、`:480/:487 get_top_capital_inflow/outflow`、`performance.py:28 extract_from_cerebro`（各 1 定义 0 引用） | WA-2 |
| 建了入口**没传参** | `tab_performance.py:65` 不传 `benchmark_returns` → 绩效页 IR 卡恒 N/A | WA-3 |
| 建了组件**没铺** | `page_header`（`ui/components.py:218`）仅 2 文件引用；裸 `st.dataframe` 20 文件 ~67 处 | WA-4 |
| 建了常量**没采用** | `TRADING_DAYS_PER_YEAR` 有了，仍有 **17 处**硬编码 252（见 §2.6） | WA-5 |

**这不是 5 笔独立欠债，是缺一道自动检查。** 手工数一遍，下轮还会再涨——所以先造探测器，再谈清理。

---

## 1. 检测项清单

统一约定：每条检测输出一个**稳定 key** = `{checker_id}:{相对路径}:{符号名}`，用于基线 diff（§6）。

| ID | 检测什么 | 怎么检测 | 假阳性风险 | 怎么压假阳性 | 命中后输出 |
|---|---|---|---|---|---|
| **WA-1** | 建了表没写过（0 行表） | 只读连库 `information_schema.tables` 逐表 `count(*)` | 合法空表（日志表、按需建缓存表） | `whitelist.json` 的 `expected_empty_tables`（**每条必须有 reason**） | 表名 / 行数=0 / 是否在白名单 / 建表来源 `file:line`（待核实：AST 扫 `CREATE TABLE`） |
| **WA-2** | 建了函数没调过（0 引用顶层 def） | AST 收集全仓顶层 `def`；再 AST 扫全部 `Call` 的 `Name/Attribute` + 全部字符串常量 + 装饰器名 | **高**（见 §1.1） | 多信号合并 + 三档分级（definitely-dead / maybe-dead / whitelisted） | `模块:行 函数名` + 分级 + 「为何疑似死」的未命中证据 |
| **WA-3** | 建了入口没传参（形参恒缺省） | 见 §3 降级方案（**只在高置信形态**下报） | **中高** | 三条件与门：默认值 `None` + 函数体有 `is not None` 分支 + 全调用点无该实参 | `函数 → 形参名` + 全部调用点 `file:line` |
| **WA-4** | 建了组件没铺（落地率） | 计数：目标组件引用数 vs 裸 `st.*` 调用数 | 中（有些裸调用是合理的） | 只报**比值/趋势**不判单点；例外走白名单 | 组件名 / 引用数 / 裸调用数 / 占比，附**逐文件清单** |
| **WA-5** | 建了常量没采用（字面量复现） | 读取 `config.py` 关键常量值，在 AST `Num/Constant` 节点中找同值 | **高**（252 可能是合法参数、SQL、日期） | **只报不改**；排除定义处/测试/注释；输出后由人按三类语义分档 | 常量名 / 值 / 命中 `file:line` 列表（**不自动替换**） |
| **WA-6**（可选，P2） | 接线后**无声失效** | AST 找高价值路径上的 `except Exception: pass` / `if x is None: return` | 中 | 白名单 + 仅扫 `backtest_utils.py`/`data/*.py` 等关键模块 | `file:line` + 被吞的调用 |

### 1.1 豁免场景登记（WA-2 的生死线）

「0 引用」的**假阳性来源**与应对（这是本主线成败关键，逐条列出**实证**的豁免类型）：

| 豁免场景 | 本仓实证 | 检测手段 |
|---|---|---|
| `if __name__ == "__main__"` 入口 | `main.py:190`、`warmup.py:46`、`tools/*.py` 各 1 处 | AST 识别 `__main__` 块，其中的 `Name` 直接计入「被引用」 |
| 被装饰器注册 | 待核实（未见 `@app.route` 类；Streamlit 用 `st.Page` 而非装饰器） | AST 收集 `decorator_list`，被装饰函数默认豁免 |
| `getattr` 动态调用 | `data/database.py:66`、`optimizer/grid_search.py:38`、`utils.py:311` | **任何** `getattr(x, <非字面量>)` 出现 → 该 checker 降级为「maybe-dead 且全局标注不可靠」 |
| **字符串**引用 | `ui/components.py:256 resolve_page()` 用 `getattr(mod,"PAGES")` + `url_path` 匹配（`components.py:271-275`）；`tab_workflow.py:273 resolve_page("advanced")` | AST 收集**所有字符串常量**做模糊匹配（函数名作子串出现即计「可能被引用」） |
| `st.Page` 多页路由 | `app.py:316-341` 注册 20 个页面的 `render` | 把 `app.py` 的 `PAGES` 字典内所有 `Name`/`Attribute` 计入被引用 |
| 被 pytest 引用 | 19 个 `tests/*.py`（147 test 函数） | **测试目录单独归类**：测试里出现 → 标记 `test-only`（合法，不算死代码，但可提示「仅测试引用」） |
| 被 `__all__` 导出 | `data/neutralize.py:40` | AST 读 `__all__` 字面量列表，列入即豁免 |
| 本就允许为空的表 | 待核实（日志/缓存类表需人工确认） | `whitelist.json` 显式列举 + reason |

> **分级而非二元**：WA-2 输出 `definitely-dead`（无任何信号命中、无豁免）、`maybe-dead`（有导出/测试引用/存在 `getattr`）、`whitelisted`。**只对 `definitely-dead` 报警**，`maybe-dead` 仅列示。

### 1.2 白名单文件：`tools/wiring_audit_whitelist.json`

沿用本仓已有 `*.json` 配置惯例（如 `data_cache/llm_config.json`），**不引新依赖**。每条目**强制**含 `reason`（+ 可选 `owner`/`since`）：

```json
{
  "expected_empty_tables": [
    {"name": "stock_news", "reason": "新闻源未接入，占位表", "since": "2026-09-25"}
  ],
  "dead_function_allow": [
    {"key": "WA-2:data/screener.py:screen_stocks", "reason": "保留至 smart_screen 稳定后删除", "since": "2026-09-25"}
  ],
  "never_passed_allow": [],
  "adoption_exempt": [],
  "magic_constant_allow": [
    {"key": "WA-5:analysis/metrics.py:176:252", "reason": "'至少一个交易日'守卫，语义非年化，见 roadmap §B-附"}
  ]
}
```

> **没有 `reason` 的条目 = 配置校验失败 → 审计自身报错退出（rc=2）**。这条设计直接堵住「随手加白名单消音」。

---

## 2. 静态可行性：诚实评估 + 降级方案

### 2.1 WA-3「恒为 None 的传参」——**可做，但只在窄形态**
**做不到**的：区分「调用点没传」和「运行时动态补参」、`**kwargs` 透传、`functools.partial`、跨模块反射注入 —— 这些静态不可判。
**降级方案（高置信形态，三条件与门）**：
1. 形参默认值为字面量 `None`；
2. 函数体内对该形参存在 `if x is not None` / `if x is None` 分支（**证明它本应被用**）；
3. 全仓**所有**调用点（AST `Call` 的 args + keywords）**均未**提供该实参。
三条同时满足才报。命中 `tab_performance.py:65`（形参 `benchmark_returns` 默认 None，`performance.py:198` 有 `is not None` 分支，唯一调用点未传）——**该案例能抓到**。
**明确不报**：任何出现 `getattr`/`**kwargs` 的模块（可靠性存疑），降级为 `maybe` 列表。

### 2.2 WA-4「恒显 N/A 的卡片」——**静态不可靠，只报代理指标**
`st.metric("信息比率", "N/A")` 是否恒 N/A，取决于**运行时**传入值，静态无法判定。**降级方案**：只测**代理信号**——
(a) 该 `st.metric` 的取值表达式来自一个「WA-3 判定为恒缺省的形参」或「能被 WA-3 覆盖的调用链」；
(b) 该分支存在 `else "N/A"` 且其条件依赖 (a)。
两条同时满足才 *提示*（非报警）。`tab_performance.py:113-115` 的 `ir` 卡满足 (a)+(b)。**一句话**：不吹能静态证明恒 N/A，只做「高度可疑」的定向提示。

---

## 3. 架构

### 3.1 放哪：**`tools/`（生产工具）+ 自检进 `tests/`**
- 主程序 `tools/wiring_audit.py`：与 `tools/check_db_integrity.py`（`if __name__=="__main__"` 同规矩）一致，argparse CLI。
- 核心逻辑与 CLI 分离：`run_audit(root, db_path, checks) -> Report`（纯函数，便于单测）。
- **不默认进 pytest**：它连库、慢、库被应用独占时会失败。**自检测试**进 `tests/test_wiring_audit_selfcheck.py`，且**不连真库**（用 fake/monkeypatch + `tmp_path`），保证锁库/无库也能跑。

### 3.2 CLI 契约
```
python -m tools.wiring_audit [--root .] [--db data_cache/stock_system.duckdb]
    [--only WA-1,WA-2] [--format console|json|markdown]
    [--baseline tools/wiring_audit_baseline.json] [--update-baseline] [--fail-on-new]
```

### 3.3 输出格式
- `console`：人读，按 checker 分组，只显**新增**（见 §6）。
- `--format json` → `tools/_wiring_audit_report.json`（**机器/CI 权威产物**）。
- `--format markdown` → 可直接灌进 M5 任务清单（§7）。

### 3.4 🔴 退出码约定（本仓 pytest rc 不可信）
| rc | 含义 |
|---|---|
| 0 | 无新增命中 |
| 1 | 有新增命中（仅 `--fail-on-new` 时） |
| 2 | **审计自身错误**（根路径错、库打不开的非锁异常、白名单缺 `reason`） |
**注意**：本仓 `pytest` 退出码**不可信**——沙箱拦临时目录清理 → 假 `rc=1`。因此：
- pytest 权威结论**必须** `pytest --junitxml=report.xml` 并解析 `testsuite` 的 `failures/errors/skipped`；
- 本审计同样**不靠进程 rc 下结论**，权威看 `_wiring_audit_report.json`。

### 3.5 库占用（WinError 32）
- WA-1 连库失败时**精确捕获锁异常 → 标 `SKIPPED`**（不是 pass、不是 fail），与 repo 现有「库锁测试精确识别后 skip」的既有做法一致（`docs/screener_review` 工程护栏末条）。
- 报告里 `WA-1: SKIPPED (db locked)`；其余 WA-2~WA-5 为纯静态，**不受库锁影响**，仍出结果。
- 需要重灌数据的清理步骤（不属本审计），回滚一律先**关应用** + 备份 `data_cache/*.duckdb.bak`。

---

## 4. 🔴 防退化自我证伪（必须有，否则就是橡皮图章）

进 pytest 的 `tests/test_wiring_audit_selfcheck.py`，四道断言：

1. **下界断言（防"什么都没扫到"）**
   审计扫到的 `.py` 文件数 ≥ **N_low**（建议按当前实测下界取值，**待核实**：先跑一次记录；本仓 `tests` 19 文件 + `tabs` 19 + `data` 30+，故下界可设 ≥ 60）；扫到的表数 ≥ **21**（本次实测 21 张）。
   → 路径写错导致空扫时，这两条**必然失败**。

2. **种入法（正向：坏了必须被抓到）** 在 `tmp_path` 造三样：
   - 一个 0 引用的顶层 `def`（种进临时副本的模块）；
   - 一张 0 行表（用 fake DB / 临时 sqlite，**不碰真库**）；
   - 一处「默认 None + 有 `is not None` 分支 + 调用点不传」的三件套。
   断言 WA-1/WA-2/WA-3 **各自命中**，且命中 key **精确等于**种入物的 key。

3. **证伪力（反向：不坏就不许抓）** 删掉种入物后，对同一 key 审计**不再命中** → 防"恒真/恒报"。

4. **白名单守门** 构造一条**缺 `reason`** 的白名单条目 → 断言审计**报错退出（rc=2）**，而非静默消音。

> 与 `tests/test_no_shadowing.py` 的既有风格一致（自带「人为造重复必须被抓」用例）。**没有第 2/3 条，本审计不可信**。

### 4.1 🔴 字符串启发式「自证伪」陷阱 + 动态构造要求（2026-09-26 追加）

**陷阱**：WA-2 的字符串启发式把**任何**含该符号名的字符串字面量视为「可能被动态引用」，
符号会从 `definitely-dead` 掉到 `maybe-dead`，**同时**移出 `analysis.dead_defs`
（WA-3 的 dead-filter 也随之失效）。实测：在 `tests/` 下种入一行
`GROUND_TRUTH = ["extract_from_cerebro"]` 后，`extract_from_cerebro` 立刻从
`definitely-dead` 掉落，`definitely-dead` 总数 26 → 25；删掉即恢复。

**后果**：自检测试**若把 ground-truth 符号名写成 `.py` 文件里的完整字符串字面量，
断言永远不可能通过**——测试自己把被测对象移出了告警面（自毁前提）。

**强制要求**（`tests/test_wiring_audit_selfcheck.py`）：
1. 🔴 **禁止**把 4 个 ground-truth 符号名写成 `.py` 内的完整字符串字面量。必须
   **从非 `.py` 数据文件读取**：`tools/wiring_audit_groundtruth.json`（推荐），
   或**动态拼接**（如 `"extract_from" + "_cerebro"`）。
2. 🔴 **自带反自证伪护栏**：断言「本测试文件自身的字符串字面量集合里**不含**这 4 个完整符号名」，
   防止后人「顺手改回字面量」再次踩坑。
3. 同理，任何新增的 ground-truth 断言都必须走数据文件 / 动态拼接，不得内联符号名。

> 说明：`tools/wiring_audit_groundtruth.json` 是**数据文件**，`_load_modules` 只 glob `*.py`，
> 故其中的符号名不会进入 `all_strings`，不会触发字符串启发式。
>
> 说明：WA-2 的分级只对 `definitely-dead` 报警；命中字符串信号 → `maybe-dead`（`--show-maybe` 可查），
> **不阻塞** `definitely-dead` 判定 —— 这是本陷阱的根因，故 ground-truth 与字符串字面量必须物理隔离。

---

## 5. 基线快照机制（首次必报一大堆）

**问题**：首次跑必然满屏命中；每轮噪音一样多 = 没人看。
**方案**（仿 ruff/mypy baseline）：
- `tools/wiring_audit_baseline.json`：存**已接受**命中的稳定 key 集合（`{checker}:{file}:{symbol}`）+ 生成时间 + 计数。
- 运行逻辑：算当前命中最全集 → **diff baseline → 只报新增**。
- 生成：首次 `python -m tools.wiring_audit --update-baseline`（写入全量）。
- 更新：`--update-baseline` 但带三道锁：
  1. **收缩守卫**：若本次删除条目数 > 新增条目数，警告「疑似刷基线」并要求显式 `--allow-shrink`（防"全量接受→基线空"）；
  2. **条目必须仍能命中**：baseline 里的 key 若已不在当前命中集（=已修好），自动标记陈旧，**鼓励删除**；若长期不删也不影响（陈旧条目仅冗余）；
  3. **单调性单测**：`assert len(baseline) >= BASELINE_FLOOR`（写死一个历史下界常量），防被刷成 0。
- **防"全量接受"**：`--update-baseline` 输出**本次新增/删除清单**到 stdout 与人 review；建议 baseline 变更走 git diff 人工过目。

---

## 6. 与 M5 的关系：探测器 vs 清理

| | M0（探测） | M5（清理） |
|---|---|---|
| 角色 | 持续**发现** | 逐项**修** |
| 产物 | `_wiring_audit_report.json` / `--format markdown` | 任务清单 + git commit |
| 触发 | 每轮开发/同步后跑 | 消费 M0 输出 |

**流转**：`M0 发现 → 灌入 M5 清单 → M5 修 → 重跑 M0 → 断言 baseline 对应条目消失（净减少）→ 更新 baseline`。
**先后**：**M0 必须先于 M5**（否则 M5 靠手数，修完还会再涨）。M0 与 M1–M4 **完全独立**，可立即并行立项。

---

## 7. 开放问题（需用户拍板）

1. **WA-2 报警档位**：`(a)` 只报 `definitely-dead`（推荐，低噪音）`(b)` 含 `maybe-dead`。
   **推荐 (a)**：`maybe-dead` 里含大量 `getattr`/测试引用场景（`data/database.py:66` 等），混入会淹没有效信号。
2. **WA-5 是否自动生成修复 PR**：`(a)` 只列清单人工分类（推荐）`(b)` 自动替换。
   **推荐 (a)**：17 处混**三种语义**（真年化 12 / 下限守卫 3 / SQL 2），自动替换会把 ② 改错、③ 改不动。
3. **是否进日常同步链**：`(a)` 手动/按需跑（推荐先如此）`(b)` 挂进 `sync_daily.bat`。
   **推荐 (a)**：先手动跑 2~3 轮、把 baseline 压实，再接定时；否则每天被同一大堆噪音刷屏。
4. **`BASELINE_FLOOR` 取值**：需要第一次实跑后由数据确定（**待核实**）。

---

## 附录：本次复核复现命令
```bash
PY="C:/Users/Administrator/AppData/Local/Programs/Python/Python312/python.exe"
# 空表实测
$PY -c "import duckdb;c=duckdb.connect('data_cache/stock_system.duckdb',read_only=True);print([t for (t,) in c.execute(\"select table_name from information_schema.tables where table_schema='main'\").fetchall() if c.execute(f'select count(*) from \"{t}\"').fetchone()[0]==0])"
# 硬编码 252 全仓（生产代码）
# → data/performance.py:154/163/165/185/190/326/327、analysis/metrics.py:176/200/287、
#    backtest/portfolio.py:186/195、data/market_regime.py:37/61、data/factors.py:101、
#    data/ml_factors.py:178、data/technicals.py:88   （共 17）
```
