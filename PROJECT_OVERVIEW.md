# WinnerK 股票查询系统 — 项目概览

> 生成时间：2026-09-17 · 基于全量代码阅读梳理，供后续功能开发/改动参考

## 一、项目定位

基于 **Streamlit** 的 A 股量化分析与选股平台（Windows 桌面使用为主），集「数据管理 → 选股筛选 → 策略回测 → ML 因子研究 → AI 解读 → 定时日报推送」于一体。仓库根目录即应用根目录，无前后端分离，是典型的**单机单进程 Streamlit 应用**。

## 二、技术栈

| 类别 | 选型 | 说明 |
|------|------|------|
| UI 框架 | Streamlit (≥1.50) | `st.navigation` 多页面路由，共 17 个页面分 3 组 |
| 回测引擎 | Backtrader | `backtest/engine.py` 的 `CerebroBuilder` 封装 |
| 超参优化 | Optuna | `optimizer/grid_search.py` |
| 本地数据库 | DuckDB | `data_cache/stock_system.duckdb`，列式存储全 A 日线 |
| 数据源 | AKShare（新浪/东财）、yfinance、通达信 .day 二进制 | `data/fetcher.py` / `data/tdx_reader.py` |
| 可视化 | Plotly + Streamlit 原生组件 | `visualization/`、`ui/charts.py` |
| ML | LightGBM + IC/IR 因子检验 | `data/ml_factors.py` |
| LLM | DeepSeek（默认）/ 通义千问 / OpenAI 兼容接口 | `data/llm_analysis.py` |
| 定时与推送 | schedule + plyer + 企微/钉钉 Webhook | `scheduler.py` |
| 基础 | pandas / numpy / requests / BeautifulSoup / lxml | |

⚠️ **注意**：`requirements.txt` 不完整（缺 backtrader、optuna、plotly、numpy、requests、schedule、plyer、lightgbm 等），实际依赖以代码 import 为准。

## 三、整体架构（分层）

```
入口层    app.py (Web主入口) · main.py (CLI回测) · warmup.py (缓存预热)
          scheduler.py (定时选股+日报+推送) · start/launch/sync_daily.bat
   │
UI 层     ui/ (theme 主题 · sidebar 侧边栏 · components 组件 · charts 图表)
          tabs/ 20 个页面模块（按 st.Page 注册进 app.py 的 PAGES 导航）
   │
业务层    strategies/ (base_strategy 基类 + 8 个策略)
          backtest/ (engine · broker A股费率 · limit 涨跌停 · analyzer · portfolio 组合回测)
          optimizer/ (Optuna 超参搜索)
          analysis/ (metrics 绩效指标 · report 报告)
   │
数据层    data/ 30+ 模块（见下文 §五）
   │
存储层    data_cache/ → stock_system.duckdb (DuckDB)
                       + *.csv (各类快照缓存) + llm_config.json + _scheduler_config.json
```

## 四、页面导航结构（app.py）

- **📈 市场分析（9 页）**：选股工作流(tab_workflow)、智能选股(tab_screener)、资金排名(tab5_market_rank)、龙虎榜(tab9_lhb)、自选股(tab_watchlist)、行业资金轮动(tab14_industry)、北向&融资(tab12_northbound)、财务分析(tab13_fundamental)、AI智能分析(tab_ai)
- **🧪 策略研究（9 页）**：单策略回测(tab1)、策略对比(tab2)、参数优化(tab3)、绩效分析(tab_performance)、组合回测(tab11_portfolio)、ML因子研究(tab_ml)、信号验证(tab_signal_validation)、策略模板(tab_strategy_templates)、量化工具箱(tab16_advanced，8合1)
- **🗄️ 数据（1 页）**：数据中心(tab15_database：TDX/AKShare/CSV 导入导出与同步)

启动时 `app.py` 自动执行：① TDX .day 增量同步（带 DuckDB 文件锁重试）；② 后台线程抓取当日全市场资金流快照（不阻塞）。

## 五、数据层模块清单（data/）

**核心存储与获取**
- `database.py` — DuckDB 核心：`daily_kline`(主键 symbol+trade_date)、`stock_info` 两张主表 + 因子缓存/行业等表；**每线程一条连接**（threading.local）解决线程安全；atexit 关闭释放文件锁；兼容 DuckDB 1.5 的 `.df()` 空结果补丁
- `fetcher.py` — 统一取数接口，缓存优先级：**DuckDB > CSV > 网络**，取到后 DB+CSV 双写；A 股走 AKShare 新浪源（东财已封禁），美股/港走 yfinance；`fetch_benchmark` 支持沪深300/中证500 基准
- `store.py` — CSV 缓存读写；`tdx_reader.py` — 通达信 .day 二进制解析（增量只读末尾 160 字节）；`sync.py` — 每日增量同步（TDX 优先、AKShare 兜底），可 CLI 运行；`import_csv.py` — CSV 导入

**实时行情与筛选**
- `screener.py` — 全 A 实时行情（新浪分页 JSON）+ 多维筛选 + 行业映射（7 天缓存）；`fund_flow.py` — 同花顺资金流（带自愈同步）；`zt_pool.py` 涨停池、`lhb.py` 龙虎榜、`northbound.py` 北向、`margin.py` 融资融券、`fundamental.py` 财务、`sentiment.py` 情绪

**分析引擎**
- `technicals.py` — 全量技术指标与 4 维诊断（`compute_full_analysis`）
- `factors.py` — 5 因子综合排名（动量/波动/成交量/趋势/回撤）
- `ml_factors.py` — 20+ 因子计算（落库缓存 + 版本号失效）→ IC/IR 检验 → LightGBM 排序 → 分层回测
- `signals.py` / `signal_tracker.py` — 市场宽度信号与信号跟踪验证
- `patterns.py`（形态扫描）、`candlestick.py`（8 种 K 线形态）、`anomaly.py`（异动检测）、`correlation.py`（相关矩阵/对冲配对）、`market_regime.py`（大盘牛熊择时序列）、`chip_distribution.py`（筹码）
- `industry.py` / `industry_db.py` — 申万行业分类与行业轮动；`batch_backtest.py` — 行业成分股批量回测
- `llm_analysis.py` — LLM 个股解读（配置持久化于 `data_cache/llm_config.json`）
- `strategy_templates.py`、`performance.py` — 策略模板与绩效辅助

## 六、策略与回测体系

- `strategies/base_strategy.py`：基类统一提供 **固定止损/止盈/跟踪止损、仓位比例、A股涨跌停约束（limit.py 按板块判断）、ST 识别、大盘择时开关**（market_regime 序列动态调仓）
- 8 个策略：双均线、MACD、RSI、布林带、三均线、KDJ、唐奇安通道、ATR 动态跟踪，均继承 BaseStrategy
- `backtest/broker.py`：A股费率模型（佣金万三、印花税卖出万五、滑点万分之一，见 config.py）
- 绩效指标（analysis/metrics.py）：累计/年化收益、夏普、卡玛、最大回撤、胜率、盈亏比 + **基准对比**（Alpha/Beta/信息比率/跟踪误差）
- `backtest/portfolio.py`：多股票等权/自定义权重组合回测 + 相关系数矩阵
- `backtest_utils.py`：UI 侧回测公共函数（数据加载缓存、指标卡片、交易明细、Optuna 目标函数）

## 七、运行与配置

- 启动：`streamlit run app.py`（或 start.bat / launch.bat）；数据预热：`python warmup.py`
- 定时同步：`sync_daily.bat` + `install_scheduled_task.bat`（Windows 计划任务）；应用内调度器 `scheduler.py`（每日选股工作流 → 日报 → 企微/钉钉/桌面推送，配置存 `data_cache/_scheduler_config.json`）
- `config.py`：DB 路径、回测默认参数（初始资金 100 万、基准沪深300、默认区间 2023-01-01~2024-12-31）、TDX vipdoc 候选路径（中信证券等 3 个目录自动探测）、LLM 配置文件路径
- CLI：`python main.py --symbol 600036 --strategy ma_cross --optimize/--compare --plot`

## 八、关键设计要点与已知注意事项

1. **DuckDB 并发**：单文件库 + Streamlit 多线程/后台调度并存，靠「每线程连接 + 锁错误重试(3次) + atexit 收尾」保障；改动数据层时必须维持该约定
2. **缓存体系多而分散**：DuckDB、CSV 快照（data_cache/*.csv）、st.cache_data、ML 因子表（带 _FACTOR_VERSION）四层，开发新功能应复用现有取数入口（fetcher/screener），避免绕过缓存直连 API
3. **代码列规范**：全系统股票代码统一 6 位字符串 zfill(6)，注意 pandas 类型推断吞前导零问题（screener 中有现成处理）
4. **表格展示规范**：`utils.render_table / format_stock_display / style_pct_col`（红涨绿跌中国配色）为统一入口，新页面应复用
5. **README 与实际有偏差**：README 描述 13 个 tab，实际 tabs/ 已扩展到 20 个页面模块；requirements.txt 依赖不全
6. **数据源脆弱性**：东财 push2 已被封禁（fetcher 中注明不再回退），实时行情依赖新浪接口分页抓取，接口变动是主要维护风险
7. **无测试、无 lint 配置**：仓库中没有任何单元测试，改动依赖人工验证（可用 CLI 入口 + 少量数据快速自测）

## 九、当前实现范围小结

✅ 已实现：全 A 日线数据管理（TDX/AKShare/CSV 三源）、8 策略回测/对比/参数优化/组合回测/绩效与基准对比、大盘择时、多因子排名与 ML 因子研究、信号验证与跟踪、智能选股/资金排名/龙虎榜/涨停池/北向融资/财务分析/行业轮动/量化工具箱(8合1)、AI 个股解读（LLM）、自选股、策略模板、定时日报与消息推送、Windows 开机/定时脚本。

❌ 未涉及：分钟级/ Tick 数据、实盘交易对接、多用户/权限、单元测试、CI、requirements 完整化。
