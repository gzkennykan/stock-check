# WinnerK 股票查询系统 · UI 刷新方案前置调研与 PRD

| 项目 | 内容 |
|------|------|
| 文档编号 | `01-research-and-prd` |
| 撰写角色 | 产品经理（许清楚） |
| 撰写日期 | 2026-09-17 |
| 目标仓库 | `D:\stock_system re`（Streamlit 单机自用 A 股量化分析平台） |
| 本文性质 | **决策依据**（非施工图）。用户明确要求「先看方案，再决定是否执行」 |
| 硬约束 | 保留 Streamlit · 不重写为 React/Vue · 不前后端分离 · 本机单人自用 · 不写生产代码 |

**用户诉求（原话）**：「现在的操作界面不太美观与不太人性化，是不是有更好的框架支持？」
澄清后确定为：保留 Streamlit 深度美化；痛点排序 ① 视觉美观度 ② 导航与信息架构；表格/图表交互、操作效率为次要。

---

## 0. 结论速览（TL;DR）

- **不建议换框架**：Streamlit 是本机自用 + 单人 + 无权限/公网需求的**最优解**；真正的短板不是框架能力，而是**项目自身的样式没有体系化**——`ui/theme.py` 只注入了字体和指标卡 CSS，颜色被硬编码散落在 19 个 tab 里，已建好的统一组件（`components.py` / `utils.render_table`）**几乎没人调用**。
- **最严重的具体问题**：全站存在 **6 处以上「绿涨红跌」（美股语义）与「红涨绿跌」（A 股语义）混用**，例如 `visualization/plotly_charts.py:127` 把策略正收益画成**绿色**、`tabs/tab16_advanced.py:793/1086/1104` 把资金净流入（正）画成**绿色**。对 A 股用户这是**误读级**缺陷。
- **推荐方案**：**方案 B（主题体系 + 组件库/设计令牌增强）为主体，吸收方案 C 的「导航分组折叠 + 参数区归位」这一高价值子集**。理由：痛点集中在「美观 + 信息架构」，而这两点**不需要动业务层**即可解决 80%；方案 C 的全量 IA 重构对单人自用是过度投入。
- **可验证目标**：全站反向配色 0 处；核心任务 ≤3 步到达；表格排序与红绿着色并存；每页均有空/加载/错误三态。

---

## 1. 现状不足诊断

### 1.1 阅读范围（可复核）

| 类别 | 已精读文件 | 行数/规模 |
|------|-----------|----------|
| 入口 | `app.py` | 243 行 |
| UI 层 | `ui/theme.py`、`ui/sidebar.py`、`ui/components.py`、`ui/charts.py` | 142 / 259 / 207 / 77 行 |
| 代表性页面 | `tabs/tab_workflow.py`(1047) · `tab_screener.py`(356) · `tab1_backtest.py`(105) · `tab16_advanced.py`(1255) · `tab15_database.py`(651) · `tab_ai.py`(558) | 6 个 |
| 通用层 | `utils.py`、`visualization/plotly_charts.py`、`.streamlit/config.toml` | 342 / 231 / 15 行 |
| 全量扫描 | 19 个 `tabs/*.py` 的 `st.dataframe(`（68 处）、硬编码色值（grep）、统一组件调用点（grep） | — |

> 说明：`tabs/` 下共 19 个 `tab_*.py` 业务模块 + `__init__.py`（=20 个文件），其中 `tab16_advanced.py`、`tab15_database.py` 是「一页多子功能」的聚合页，故 `app.py` 只注册 17 个页面。

### 1.2 问题清单（按严重度分级，含文件/行级证据）

#### P0 — 阻塞体验（会导致误读或走不通）

| # | 问题 | 证据（文件:行） | 影响 |
|---|------|----------------|------|
| P0-1 | **涨跌配色语义全站混用**：存在「正收益=绿」「净流入=绿」等美股语义，与 A 股「红涨绿跌」相反 | `visualization/plotly_charts.py:127`（年化收益正=绿）；`tabs/tab16_advanced.py:793,1086,1104`（资金净额/ MACD 柱 负红正绿）；`tabs/tab16_advanced.py:949`（价格在 MA 上方=绿=看多）；`tabs/tab12_northbound.py:339`（融资净额 负红正绿）；`tabs/tab14_industry.py:239`（行业高热度=绿，正面=绿） | **误读级**：用户可能把盈利看成亏损、把流出看成流入 |
| P0-2 | **同一文件内红绿语义自相矛盾** | `tabs/tab14_industry.py:239`（高热度=绿 #4CAF50）vs `:334`（高温=红 #E53935） | 用户在**同一页**看到两套规则，彻底失去颜色直觉 |
| P0-3 | **统一组件已建但基本未被采用**（设计系统空转） | 定义处：`utils.py:191 display_kpi_row`、`utils.py:312 render_table`、`ui/components.py:55 metric_cn`、`:138 empty_state`、`:151 loading_state`、`:158 error_retry`；调用点：**全仓库 0 处**（`render_table`/`display_kpi_row`/`loading_state`/`empty_state`/`error_retry`/`metric_cn` 仅出现在定义文件） | 68 处 `st.dataframe` 各自手写格式化 → 视觉必然不一致，后续改版要改 68 处 |
| P0-4 | **导航语义冲突**：侧边栏同时存在「信号验证」与「策略模板 · 信号验证」两个页面名 | `app.py:209`（title="信号验证"）与 `app.py:210`（title="策略模板 · 信号验证"） | 用户无法判断该点哪个，信息架构不可信 |
| P0-5 | **回测页二级 gating**：未先在侧边栏切到「回测工作台」模式 → 页面直接空白提示 | `tabs/tab1_backtest.py:19-21`；模式开关在 `ui/sidebar.py:85-88` | 首屏效率杀手：打开回测页看到一句提示，需回侧边栏再操作一次 |
| P0-6 | **17 个页面挤在侧边栏一屏内平铺**，无折叠、无二级、仅靠粗体分组名区隔 | `app.py:190-216`（17 个 st.Page）；`ui/sidebar.py:68-77`（`st.sidebar.markdown("**分组**")` + 逐条 `page_link`）；`app.py:234,237,239`（3 个 divider 把导航与 3 个控制块切开） | 侧边栏需滚动才能看全，导航发现成本高 |

#### P1 — 明显影响体验

| # | 问题 | 证据 | 影响 |
|---|------|------|------|
| P1-1 | **侧边栏职责过载**：导航 + 工作模式 radio + 全局搜索 + 5 列快捷选股 + 最近访问 + 回测参数（策略/参数/风控/日期/基准/运行按钮）+ 日报推送设置，全部堆在一列 | `app.py:232-239` 调用顺序；`ui/sidebar.py:79-135`（全局控制）、`:138-207`（回测参数）、`:209-259`（推送设置） | 侧边栏成「杂物抽屉」，与「回测参数」无关的页面（如龙虎榜、财务分析）也被迫承载它 |
| P1-2 | **折叠 ≠ 不执行**：`st.sidebar.expander` 仅视觉折叠，参数控件每次重跑仍全部求值 | `ui/sidebar.py:138-143` 注释自述「内容每次重跑都会求值（expander 仅视觉折叠）」；控件体 `:144-206` | 明知不用也付出计算与状态耦合成本 |
| P1-3 | **嵌套过深**：页面级 tab 套功能级 tab，再套 expander | `tabs/tab16_advanced.py:1236-1252`（1 页 7 个 sub-tab）、`:1040`（内层再 2 tab）；`tabs/tab15_database.py:622-624`（8 个 sub-tab）；`tabs/tab_screener.py:16-18`（筛选区 5 个 tab 塞进 1 个 expander） | 层级 3~4 层，用户容易「迷失在 tab 里」 |
| P1-4 | **参数区与结果区混杂**：筛选/参数未与结果做视觉分区，纵向线性堆叠 | `tabs/tab_screener.py:11-153`（先 expander 参数，紧接 st.subheader 结果）；`tabs/tab_workflow.py:277-681`（单 render 函数 ~400 行，7 个步骤 expander 顺序堆叠 + 候选池 + 深度诊断） | 结果区被参数挤压到屏幕外 |
| P1-5 | **状态反馈不成体系**：加载多用 `st.spinner`，空态多用 `st.info("👆 点击…")`，错误直接 `st.error(str(e))` | 加载：`tabs/tab_screener.py:289,337`、`tabs/tab16_advanced.py:89,232,299`；空态：`tabs/tab_screener.py:347`、`tabs/tab16_advanced.py:96`、`tabs/tab_workflow.py:398,431,464,516,544,574,598`；错误：`tabs/tab_workflow.py:376,411,445,478,558,588` | 无「预计耗时」「可重试」「为什么空」的稳定语汇；`loading_state/empty_state/error_retry` 明明已实现却闲置 |
| P1-6 | **无数据新鲜度提示**：缓存命中、同步时间、数据截止日等信息只藏在侧边栏一行 caption | `ui/sidebar.py:23-51 _data_status()`；主区无提示 | 用户无法判断「我看到的数是不是今天的」——对量化工具是信任问题 |
| P1-7 | **表格交互上限被自我限制**：红绿着色与排序互斥，代码里明确注明 | `utils.py:296-298` 注释「着色列会牺牲该列的可排序性」；`tabs/tab_screener.py:205,260` 用 `style_pct_col` → 涨跌幅列不可排序 | 选股场景最想排序的列恰好不可排序 |
| P1-8 | **导出能力零散**：仅少数页面有导出按钮 | 有：`tabs/tab_screener.py:271`、`tabs/tab16_advanced.py:176`；多数页（工作流/龙虎榜/北向/财务/自选）无 | 拿到候选池后无法带出 |
| P1-9 | **图表配置未收敛**：大量硬编码高度与散落色值 | 高度硬编码：`tabs/tab16_advanced.py:122,145,274,311,370`、`tabs/tab_ai.py:491`；散落色值：`tabs/tab_ai.py:480,485`、`tab_performance.py:163`、`tab_ml.py:201`、`tab11_portfolio.py:60,297` | 同一应用内图表节奏不一致 |
| P1-10 | **`dragmode="pan"` 与用户预期冲突** | `ui/theme.py:88` | 用户拖拽想框选缩放，实际平移，需学习 Plotly 工具栏 |
| P1-11 | **AI 智能分析页归组语义不符**：含舆情分析、组合诊断，却放在「📈 市场分析」组 | `app.py:200`；内容见 `tabs/tab_ai.py:131-133`（4 个 tab：单股/舆情/批量/组合） | 分组名「市场分析」无法覆盖 LLM 解读语义 |

#### P2 — 锦上添花

| # | 问题 | 证据 | 影响 |
|---|------|------|------|
| P2-1 | `config.toml` 主题仅用 6 个基础键 | `.streamlit/config.toml:1-7`（base/primaryColor/backgroundColor/secondaryBackgroundColor/textColor/font） | 未使用 `baseRadius`/`borderColor`/`baseFontSize`/`chartCategoricalColors` 等新能力 |
| P2-2 | 无字号阶梯 token，图表字号散落 | `ui/theme.py` 仅有 `RADIUS`/`SPACE`；字号出现在 `theme.py:51,56,78`、`components.py:36,82,83,101,109,127,143` | 无法统一调版 |
| P2-3 | 文本型组件全部靠 `unsafe_allow_html` 手搓内联样式 | `ui/components.py:24-38,73-86,115-133,138-148,184-206` | 不可主题化、深色模式必然失效、样式分散 |
| P2-4 | 无深色模式 | `.streamlit/config.toml:2 base="light"` | 夜间看盘不友好（本机自用可作为加分项） |
| P2-5 | 无 lint / 无测试，改版无回归网 | `PROJECT_OVERVIEW.md §八.7`；仓库无 `tests/`、无 lint 配置 | 视觉重构只能人工回归 |
| P2-6 | `requirements.txt` 不全 | `PROJECT_OVERVIEW.md §二` 已注明 | 若引入新组件库需补齐依赖声明 |

### 1.3 分维度小结

| 维度 | 现状评分（1-5） | 一句话判断 |
|------|:---:|------|
| 导航与信息架构 | **2** | 有分组但无层级；命名冲突；职责混乱；17 页平铺 |
| 视觉一致性 | **2** | 有 token 文件但落地率低；配色语义自相矛盾是最致命项 |
| 状态反馈 | **2** | 组件已实现但闲置，页面各写各的 info/spinner/error |
| 表格与图表交互 | **2.5** | 有 `column_config` 基础，但排序/着色互斥、无导出、无联动 |
| 首屏效率 | **2** | 二级 gating + 默认落在重操作页 + 关键结果默认折叠 |

---

## 2. GitHub 竞品与参考项目调研

> **核实方式**：全部通过 GitHub REST API `api.github.com/repos/...` 读取 `stargazers_count` / `license.spdx_id` / `pushed_at`。
> **核实日期：2026-09-17**（star 数会持续变动，下表为当日快照）。

### 2.1 A 类 — 量化 / 股票分析类应用（看信息架构与看板组织）

| # | 项目 | Star（2026-09-17） | 许可证 | 定位 | 可借鉴点 | 不可借鉴 / 不适用原因 |
|---|------|:---:|:---:|------|---------|---------------------|
| A1 | [OpenBB-finance/OpenBB](https://github.com/OpenBB-finance/OpenBB) | **73,125** | NOASSERTION（自定义） | 面向分析师/量化的开放数据平台（CLI + 终端 UI） | ① **「数据 → 分析 → 视图」三段式**信息架构；② 统一的 **Provider/Extension 抽象**（与我们 `data/fetcher.py` 缓存优先级思路同源）；③ 命令面板 + 快捷键驱动的高效交互；④ 统一 deep-link 路由（`?symbol=`） | 它是**独立桌面终端**（非 Streamlit），整套 UI 无法移植；引入其成熟插件需 npm 组件链——与本任务「不引入 npm/React 构建链」冲突 |
| A2 | [freqtrade/freqtrade](https://github.com/freqtrade/freqtrade) | **54,447** | GPL-3.0 | 加密货币交易机器人 + 回测/超参优化 | ① **回测结果页组织**：摘要指标 → 资金曲线 → 交易明细 → 逐笔/逐对分析，层层下钻；② 「配置分组 + 结果分区」的独立 tab 结构；③ 回测与超参优化的**参数区显式化**（不藏在全局侧边栏） | GPL-3.0 有传染性，**不可直接取代码**；且其 UI 是自建 Web（非 Streamlit），仅可借鉴结构 |
| A3 | [microsoft/qlib](https://github.com/microsoft/qlib) | **48,628** | MIT | AI 量化投资平台（研究 → 生产流水线） | ① **工作流编排**思想：数据 → 因子 → 模型 → 回测 → 报告，与 `tab_workflow.py` 的 7 步闭环可对照优化；② 可复现实验的「配置即记录」；③ 因子研究页的 IC/IR 与分层呈现 | 几乎无成品 GUI（以 Notebook/CLI 为主），UI 借鉴价值低；其内部数据格式与 DuckDB 方案重叠但更重 |
| A4 | [vnpy/vnpy](https://github.com/vnpy/vnpy) | **45,414** | MIT | 国内主流 Python 量化交易平台框架 | ① **模块化 App 画廊**：功能以「应用」为单位注册，天然可分组；② 统一的**参数面板 + 图表区 + 日志区**三栏布局；③ 中文本土化术语体系（可直接抄命名） | 其 UI 为 PyQt 桌面客户端，技术栈不可复用；视觉风格偏工控，不宜照搬 |
| A5 | [pythonstock/stock](https://github.com/pythonstock/stock) | **7,877** | Apache-2.0 | 中文股票系统（Python，含 Web 前端） | ① **中文场景的看板组织**（大盘 → 板块 → 个股 → 自选的分层）；② 数据处理/展示分层清晰；③ 与我们的痛点（A 股 + 中文 + 多数据源）**语境最接近** | 技术栈偏 web.py/自建前端，非 Streamlit；工程较老、UI 观感一般，**只借结构不借皮** |
| A6 | [cn-vhql/STIP](https://github.com/cn-vhql/STIP) | **16** | NOASSERTION | 「界面美观」的 Streamlit 股票技术指标回测平台（自述） | ① **同为 Streamlit 的金融应用**，可看其如何用 `st.tabs` + Plotly 组织指标/条件/回测三段；② 侧边栏参数 → 主区结果的清晰分区 | **Star 极低（16）且 2025-10 后无更新**，工程成熟度不足，只作「同类 Streamlit 长什么样」的观感参考，不作标准 |

### 2.2 B 类 — Streamlit 生态美化与交互增强（**本次真正能直接用的工具箱**）

| # | 项目 | Star（2026-09-17） | 许可证 | 最近推送 | 定位 | 可借鉴点 | 不可借鉴 / 不适用原因 |
|---|------|:---:|:---:|:---:|------|---------|---------------------|
| B1 | [streamlit/streamlit](https://github.com/streamlit/streamlit) | **45,771** | Apache-2.0 | 2026-09-17（活跃） | 框架本体 | **官方 `[theme]` 体系已足够强**：`base`、`primaryColor`、`backgroundColor`、`secondaryBackgroundColor`、`textColor`、`linkColor`、`baseRadius`、`buttonRadius`、`borderColor`、`dataframeBorderColor`、`dataframeHeaderBackgroundColor`、`showWidgetBorder`、`showSidebarBorder`、`baseFontSize`、`baseFontWeight`、`headingFontSizes`、`metricValueFontSize`、`chartCategoricalColors` / `chartSequentialColors` / `chartDivergingColors`、`fontFaces` | 仅靠主题不能解决「组件粒度」问题（如语义徽章、结论卡）；且部分新键需较新 Streamlit（项目已 ≥1.50，满足） |
| B2 | [PablocFonseca/streamlit-aggrid](https://github.com/PablocFonseca/streamlit-aggrid) | **1,295** | MIT | 2026-08-18（活跃） | Ag-Grid 表格组件 | ① **列筛选 / 排序 / 固定列 / 分组 / 分页 / 行选择**一次到位；② 可**单元格条件着色**（红涨绿跌不再牺牲排序）；③ 支持 `onSelectionChanged` → 实现**表格↔图表联动** | 内嵌 Ag-Grid（Javascript 组件），首屏体积与渲染成本高于原生表格；**行选择事件会造成页面重跑**，需用 `session_state` 承接；对「本机单人」可接受，但要控制使用页面数（建议只用于选股/龙虎榜/资金排名这 3~4 个核心大表） |
| B3 | [okld/streamlit-elements](https://github.com/okld/streamlit-elements) | **921** | MIT | 2023-09-01（**停更约 3 年**） | Material UI 组件 + 可拖拽仪表盘 | ① **可拖拽/可缩放看板**（自定义首页）理念；② Material UI 卡片风格参考 | **已长期停更**，与新版 Streamlit 兼容风险高；拖拽布局对单人自用是「玩具感 > 实用性」，**不推荐** |
| B4 | [arnaudmiribel/streamlit-extras](https://github.com/arnaudmiribel/streamlit-extras) | **973** | Apache-2.0 | 2026-08-31（活跃） | 实用小组件合集 | ① `st.card` 式**卡片容器**替代手搓 `unsafe_allow_html`；② **进度条/步骤条/徽章/标签**等开箱组件；③ 与 `components.py` 现有自制件（badge / stepper / conclusion_card）**职责高度重合**，可直接替换手搓 HTML | 单个组件曾出现过与新版 Streamlit 的兼容小问题（需锁版本并回归）；**不建议全量引入**，只挑卡片/步骤/徽章等 3~5 个 |
| B5 | [victoryhb/streamlit-option-menu](https://github.com/victoryhb/streamlit-option-menu) | **704** | MIT | 2024-10-09（**约 2 年未更新**） | 图片/图标式菜单 | ① 用**图标+文字**的竖向菜单替代纯文本 `page_link`，视觉更「产品化」；② 支持分组菜单 | 停更较久；且 `st.navigation` + `page_link` 已能满足「分组折叠」，**收益/风险比不划算**，列为备选 |
| B6 | [nicedouble/StreamlitAntdComponents](https://github.com/nicedouble/StreamlitAntdComponents) | **558** | MIT | 2024-08-05（**约 2 年未更新**） | Ant Design 组件（按钮/分段/标签页/时间线/步骤条） | ① `segmented` 替代 `st.radio` 做**模式切换**（更紧凑）；② `steps` 组件做**闭环进度条**（正好替换 `components.stepper`）；③ 更精致的 `tabs` | 停更约 2 年，新版 Streamlit 兼容性需实测；引入后**样式体系会与原生组件混搭**，需先定「哪些页面用 AntD、哪些用原生」的边界 |
| B7 | [gabrieltempass/streamlit-navigation-bar](https://github.com/gabrieltempass/streamlit-navigation-bar) | **179** | MIT | 2024-05-13（**约 2 年未更新**） | 顶部导航栏 | ① **顶部横向导航**方案，可把 17 个页面从侧边栏解放出来 | Star 低 + 停更；顶部导航在**宽屏才有优势**，且项目已有 `st.navigation(position="hidden")` 自建侧边栏方案，**改造收益低** |

### 2.3 调研结论（最值得借鉴的 3 项）

1. **B1 Streamlit 官方 `[theme]` 体系（首选、零依赖风险）**
   `.streamlit/config.toml` 已支持 `baseRadius` / `borderColor` / `baseFontSize` / `chartCategoricalColors` / `chartDivergingColors` 等一系列键。**只用改配置**就能统一圆角、描边、字号阶梯和图表的分类/发散色板——这意味着「全站红涨绿跌」可以在**配置层**一次性收敛（配合少量代码替换硬编码色值），这是性价比最高的一步。

2. **B2 streamlit-aggrid（表格交互的唯一必要增量）**
   当前最大的自我设限是 `utils.py:296-298` 明确的「着色列不可排序」。Ag-Grid 能同时给到**排序 + 筛选 + 条件着色 + 行选择**，并让「点表格行 → 图表/诊断区联动」成为可能。建议**只用在 3~4 个核心大表**页面（智能选股、资金排名、龙虎榜、选股工作流），避免全局重跑成本。

3. **A4 vnpy + A1 OpenBB 的信息架构（结构借鉴，不取代码）**
   vnpy 的「以应用为单位注册 → 天然可分组」与 OpenBB 的「数据 → 分析 → 视图」三段式，正好对应本项目的痛点：把 17 个页面从「实现模块名」重构成「我要干什么」（看盘 / 选股 / 验证策略 / 管数据）的**任务式分组**，并为每页定义统一的「页面头 → 参数区 → 结果区」三段结构。

**明确不建议引入的**：`streamlit-elements`（停更 3 年 + 拖拽布局玩具感）、`streamlit-navigation-bar`（低 star + 停更 + 与现有自建侧边栏重复）、`streamlit-option-menu`（停更 + 收益低）。

---

## 3. 候选方案对比

### 3.1 三个候选方案

**方案 A — 纯主题与 CSS 美化**
改造 `.streamlit/config.toml` 主题键 + 扩展 `ui/theme.py` 设计令牌（配色/字号/圆角/阴影）+ 替换 6 处反向硬编码色值 + 少量全局 CSS。
不引入任何新依赖。

**方案 B — 主题 + 组件库/设计令牌增强**（在 A 之上）
在 A 的基础上：把 `ui/components.py` / `utils.render_table` 的自制组件**真正落地**到各页；为 3~4 个核心大表引入 `streamlit-aggrid`；挑 3~5 个 `streamlit-extras` 小组件替换手搓 HTML；统一图表底座与高度。

**方案 C — 主题 + 组件库 + 信息架构重构**（在 B 之上）
在 B 的基础上：重构侧边栏导航（分组可折叠、任务式命名、消除命名冲突）；把「回测参数」从全局侧边栏迁入回测页内参数区（仍用 `session_state` 共享）；解掉 `tab16`/`tab15` 的深层嵌套；定义「页面头 + 参数区 + 结果区」标准三段式并逐页改造。

### 3.2 对比表

| 对比项 | 方案 A 主题+CSS | 方案 B 主题+组件库 | 方案 C 主题+组件库+IA重构 |
|--------|----------------|-------------------|--------------------------|
| **改动范围（文件）** | `.streamlit/config.toml`、`ui/theme.py`、约 8 个含硬编码色的 tab（仅改色值） | A 全部 + `ui/components.py`、`utils.py`、`ui/charts.py`、约 12~15 个 tab（组件替换） | B 全部 + `app.py`、`ui/sidebar.py`、`tabs/tab16_advanced.py`、`tab15_database.py`、`tab_screener.py`、`tab1_backtest.py` 等（结构调整） |
| **改动页面数** | ~8（改色） | ~15（换组件） | **17 全量** |
| **预估工作量级** | **S（1~2 人日）** | **M（3~5 人日）** | **L（8~15 人日）**，且需多轮人工回归 |
| **新增依赖** | 0 | 2~3 个（`streamlit-aggrid`、可选 `streamlit-extras`） | 同 B |
| **风险** | 极低（配置 + 色值替换） | 中（组件兼容性、页面重跑、样式混搭需定边界） | **中高**：动导航与路由易踩 `page_link`/`switch_page` 与 `url_path` 的坑（现有 `tabs/tab_workflow.py:272` 已依赖 `st.switch_page("advanced")`）；`session_state` 跨页共享需保契约 |
| **视觉效果上限** | 中（一致性大幅改善，但布局密度/交互层次不变） | **高**（表格、卡片、徽章、图表全部升级） | 高（在 B 之上再加「结构清晰度」） |
| **对现有业务逻辑影响** | **零**（UI 层局部） | 极低（业务层 `strategies/`/`backtest/`/`data/` 完全不动） | 低（仍不动业务层，但需重排 UI 调用顺序与 `session_state` 键位） |
| **可回退性** | ✅ 极易（改回 config/色值） | ✅ 易（组件替换按页灰度，`streamlit-aggrid` 可单页开关） | ⚠️ 中（导航结构调整需整页回滚） |
| **是否解决痛点①（美观度）** | 部分 | **是** | 是 |
| **是否解决痛点②（信息架构）** | 否 | 部分（组件层面更清晰） | **是** |
| **超预算风险** | 无 | 低 | **高**（17 页全量，无测试网兜底） |

### 3.3 推荐方案与理由

> **推荐：方案 B 为主体 + 吸收方案 C 的 3 个高价值子项**（下称「B+」）

理由（对齐「本机自用 + 痛点集中在美观与信息架构」）：

1. **痛点① 美观度**：根因是「设计令牌未落地 + 配色语义混乱」，方案 B 已能覆盖 80%（配置层 + 组件落地）。
2. **痛点② 信息架构**：**不需要全量重构**——只需从 C 中抽取 3 个高收益低风险子项即可解决绝大部分不适：
   - **C-a 消除导航命名冲突**（`app.py:209/210` 改名并明确职责）——1 行改动，收益高；
   - **C-b 侧边栏导航分组可折叠 + 任务式重命名**（改 `ui/sidebar.py:68-77`，`st.navigation` 结构保持）——局部改动；
   - **C-c 把「回测参数」从全局侧边栏迁到回测页内参数区，并解掉 `tab1_backtest.py:19-21` 的 gating**——`session_state` 键位不变，共享契约保留。
3. **避免过度投入**：方案 C 全量 17 页重构，在**无测试、无 lint**（`PROJECT_OVERVIEW.md §八.7`）的前提下回归成本极高，且单人自用场景对「布局范式」的边际收益远低于对「视觉一致性」的收益。
4. **可回退性**：B+ 的改动集中在 UI 层与配置层，业务层零侵入，任一步都可单独回滚。

**执行顺序建议**：A（0 依赖打底，先修 P0-1/P0-2 配色语义）→ C-a/C-b（低风险导航修复）→ B（组件落地 + aggrid 单页试点）→ C-c（参数区归位）。**每一步结束都可停下来让用户验收。**

---

## 4. 完整 PRD

### 4.1 竞品对比表（面向本项目的取舍结论）

| 参考对象 | 类型 | Star | 借鉴层级 | 借鉴什么 | 明确不借鉴什么 |
|---------|------|:---:|---------|---------|--------------|
| OpenBB | 竞品（同类功能） | 73,125 | 信息架构 | 数据→分析→视图三段式；deep-link 路由 | 独立终端 UI、npm 插件链 |
| freqtrade | 竞品（同类功能） | 54,447 | 页面组织 | 回测结果「摘要→曲线→明细→下钻」 | GPL-3.0 代码（传染性）；自建 Web 栈 |
| qlib | 竞品（研究向） | 48,628 | 工作流 | 因子→模型→回测→报告的编排与可复现 | 无成品 GUI；更重的数据管线 |
| vnpy | 竞品（框架） | 45,414 | 布局与命名 | 「应用」为单位注册→可分组；三栏布局；中文术语 | PyQt 技术栈；工控风视觉 |
| pythonstock/stock | 竞品（中文语境） | 7,877 | 看板分层 | 大盘→板块→个股→自选的信息分层 | 自建前端技术栈；陈旧工程 |
| STIP | 同类 Streamlit 应用 | 16 | 观感 | Streamlit 金融页的 tab/Plotly 组织方式 | 工程成熟度（star 低、已停更） |
| Streamlit 官方 theme | 工具箱 | 45,771 | **直接使用** | `[theme]` 全量键（圆角/描边/字号/图表色板） | — |
| streamlit-aggrid | 工具箱 | 1,295 | **直接使用** | 排序+筛选+条件着色+行选择 | 全页铺开（只用于 3~4 核心大表） |
| streamlit-extras | 工具箱 | 973 | 按需使用 | 卡片/步骤条/徽章（替换手搓 HTML） | 全量引入 |
| StreamlitAntdComponents | 工具箱 | 558 | 备选 | `segmented` 模式切换、`steps` 进度条 | 停更风险；UI 体系混搭需定边界 |
| streamlit-option-menu | 工具箱 | 704 | 不推荐 | — | 停更约 2 年、收益低 |
| streamlit-elements | 工具箱 | 921 | 不推荐 | — | 停更约 3 年、拖拽布局玩具感 |
| streamlit-navigation-bar | 工具箱 | 179 | 不推荐 | — | 低 star + 停更 + 与自建侧边栏重复 |

### 4.2 Mermaid 象限图（改造收益 × 实施成本）

> 横轴=实施成本（左低右高），纵轴=改造收益（下低上高）。坐标 0~1。

```mermaid
quadrantChart
    title 候选方案与参考定位：改造收益 vs 实施成本
    x-axis 低实施成本 --> 高实施成本
    y-axis 低改造收益 --> 高改造收益
    quadrant-1 值得投入
    quadrant-2 快速见效
    quadrant-3 暂缓
    quadrant-4 谨慎评估
    "方案A 主题+CSS": [0.18, 0.50]
    "方案B 主题+组件库": [0.48, 0.80]
    "B+ 推荐(含3项IA修复)": [0.60, 0.90]
    "方案C 全量IA重构": [0.85, 0.95]
    "React前后端分离重写": [0.97, 0.88]
    "OpenBB级终端重写": [0.92, 0.92]
    "STIP单页看板风格": [0.30, 0.35]
```

**读图**：`B+` 位于「高收益 / 中低成本」区间——这是本次推荐。方案 C 收益仅比 B+ 高一点，成本却陡增；React 重写与 OpenBB 级重写落在「高成本 / 收益不增」的**谨慎评估**象限（对单人自用属于负收益）。

### 4.3 产品定位与目标

**定位**：把 WinnerK 从「功能齐全但界面拼装感强的内部工具」，升级为「**单人自用的专业级 A 股研究工作台**」——不增加功能，只提升**可信度、一致性与到达效率**。

**三个正交目标（可验证）**：

| 目标 | 定义 | 可验证验收标准 |
|------|------|--------------|
| **G1 视觉一致性** | 全站颜色/字号/间距/圆角/卡片有唯一来源（设计令牌），配色语义唯一 | ① `grep` 统计，`tabs/`+`visualization/` 内**硬编码色值从当前 40+ 处降至 ≤5 处**（仅保留 token 定义处）；② **反向涨跌配色 0 处**（正收益/净流入必为红 `#E4393F`，负必为绿 `#2E9E44`）；③ 全站页面 `border-radius`、`border-color` 与 config.toml 主题一致 |
| **G2 信息架构** | 用户按「我要干什么」找页面，而不是按代码模块名 | ① **核心任务 ≤3 步到达**（例：打开 → 「看某只票」组 → 输入代码 → 看到诊断，≤3 步）；② 导航层级 ≤2（分组 → 页面），且**无同名/近义冲突**；③ 17 个页面 100% 归入任务式分组 |
| **G3 交互效率** | 数据既能看也能带走 | ① 核心大表页面（≥4 个）的**涨跌幅列可排序且同时红绿着色**；② 每页至少 1 个导出入口；③ 每页具备**空/加载/错误**三态且语汇统一 |

**非目标（本次明确不做）**：不改业务逻辑；不引入前后端分离；不做多用户/权限；不做公网部署；不做移动端适配。

### 4.4 用户故事（聚焦单人自用）

| # | 角色 | 我想要 | 以便 | 关联目标 |
|---|------|--------|------|---------|
| US-1 | 本机单人用户（早上开盘前） | 打开软件就能看到「数据新鲜度 + 我的自选 + 今日候选池」 | 30 秒内知道今天该看什么，而不是先找页面 | G2 |
| US-2 | 用户 | 导航按「看盘 / 选股 / 验证策略 / 管数据」来分组并折叠 | 我不用记住 17 个页面名，也不会点错「信号验证」和「策略模板」 | G2 |
| US-3 | 用户 | 所有涨跌/资金流数字统一红涨绿跌 | 我不会把一笔亏损或资金流出误读成利好 | G1 |
| US-4 | 用户 | 参数与结果在同一页分区呈现，结果区有明确的空/加载/错误提示与预计耗时 | 我知道「是不是没数据」还是「还在算」 | G1 G3 |
| US-5 | 用户 | 表格可排序、可筛选，同时保留红绿着色 | 我能按涨跌幅/资金净额排序找出最强的票，且一眼看出方向 | G3 |
| US-6 | 用户 | 候选池/排名表能一键导出 | 我能把结果带出去做后续跟踪 | G3 |
| US-7 | 用户（夜间） | 有一个更耐看的深色模式（可选） | 晚上看盘不刺眼 | G1（P2） |

### 4.5 需求池（P0 / P1 / P2）

> 每条含：**用户价值** · **改动文件** · **验收标准**。

#### P0 — Must have（不做则改版无意义）

| ID | 需求 | 用户价值 | 改动文件 | 验收标准 |
|----|------|---------|---------|---------|
| **P0-1** | **统一涨跌配色语义（红涨绿跌）** —— 修正 6 处反向配色 | 消除「把盈利看成亏损」的误读风险（P0-1/P0-2） | `visualization/plotly_charts.py:127`；`tabs/tab16_advanced.py:793,949,1086,1104`；`tabs/tab12_northbound.py:339`；`tabs/tab14_industry.py:239,334` | 全站任一「正收益/净流入/看多」渲染为 `UP=#E4393F`，「负/流出/看空」为 `DOWN=#2E9E44`；`grep` 反向模式 0 命中 |
| **P0-2** | **建立设计令牌（配色/字号/间距/圆角/阴影）单一来源** | 让「一致」可维护，不再散落（P0-3/P2-2） | `ui/theme.py`（扩展 token）、`.streamlit/config.toml` | `theme.py` 导出 `FONT_SIZE`/`SHADOW`/`CHART_H` 等 token；各页引用而非硬编码；硬编码色值 ≤5 处 |
| **P0-3** | **落地统一组件，消灭重复实现** | 68 处手写表格收敛为 1 处，改版成本从 68 降到 1（P0-3） | `utils.py`（`render_table`/`display_kpi_row`）、`ui/components.py`（`empty_state`/`loading_state`/`error_retry`/`metric_cn`）、全部含表页面 | `render_table` 在 ≥12 个页面被调用；`empty_state`/`loading_state`/`error_retry` 各 ≥5 处调用；不再出现裸 `st.error(str(e))` |
| **P0-4** | **消除导航命名冲突与归组错误** | 导航可信（P0-4/P1-11） | `app.py:200,209,210` | 「信号验证」与「策略模板」职责边界清晰、名称不含歧义；AI 页移出「市场分析」组或改组名 |
| **P0-5** | **解掉回测页二级 gating** | 首屏一步到位（P0-5） | `tabs/tab1_backtest.py:19-21`、`ui/sidebar.py:85-88` | 直接打开回测页即可看到参数区与结果区，无需先切模式 |
| **P0-6** | **侧边栏导航可折叠分组 + 任务式命名** | 17 页不再一屏平铺（P0-6） | `ui/sidebar.py:68-77`、`app.py:190-216` | 侧边栏折叠态下一屏可见全部分组；展开任一分组见其页面；分组名采用任务语汇 |
| **P0-7** | **统一页面头规范 `page_header()`** | 每页一眼知道「我在哪、这页看什么、数据多新」（P1-6） | 新增于 `ui/components.py`；17 个页面调用 | 每页首屏有：页面标题 + 一句话说明 + 数据截止日/同步时间徽标 |
| **P0-8** | **统一三态（空/加载/错误）语汇** | 不再猜「是没数据还是还在算」（P1-5） | `ui/components.py`、各页 | 空态：图标+原因+下一步动作；加载态：文案+预计耗时；错误态：摘要+重试按钮 |

#### P1 — Should have

| ID | 需求 | 用户价值 | 改动文件 | 验收标准 |
|----|------|---------|---------|---------|
| **P1-1** | 核心大表引入 `streamlit-aggrid`（排序+筛选+条件着色+行选择） | 解开「着色列不可排序」的死结（P1-7） | `utils.py`（新增 `render_grid`）、`tabs/tab_screener.py`、`tab_workflow.py`、`tab5_market_rank.py`、`tab9_lhb.py` | 4 个页面涨跌幅列可排序且同时红绿着色；行选择可触发联动 |
| **P1-2** | 统一导出入口（每页至少 1 个） | 结果可带走（P1-8） | 各页 + `utils.py` 新增导出辅助 | ≥90% 页面有导出按钮，文件名含时间戳 |
| **P1-3** | 图表底座统一（高度响应式 + `hovermode`/`dragmode` 规范） | 图表节奏一致、缩放符合直觉（P1-9/P1-10） | `ui/theme.py:88`、`ui/charts.py`、各页 Plotly 调用 | `dragmode` 改为框选缩放（`zoom`）或提供明确切换；高度不再逐处硬编码 |
| **P1-4** | 参数区从全局侧边栏迁入回测页内（保留 `session_state` 共享） | 侧边栏不再背负全站参数（P1-1/P1-2） | `ui/sidebar.py:138-207`、`tabs/tab1_backtest.py`、`tab2_compare.py`、`tab3_optimize.py` | 非回测页面侧边栏不再出现「回测参数」；回测相关页的 `session_state` 键位不变 |
| **P1-5** | 缓存与数据新鲜度可视化 | 建立对数据的信任（P1-6） | 各页 + `ui/components.py` | 每页显示数据截止日/上次刷新时间；命中缓存有轻提示 |
| **P1-6** | 降低 `tab16`/`tab15` 嵌套深度 | 不再「迷失在 tab 里」（P1-3） | `tabs/tab16_advanced.py:1236-1252`、`tab15_database.py:622-624` | 单页 tab 数 ≤5，超出部分改为左侧分组或独立页 |
| **P1-7** | 结果前置：关键结论上移到首屏 | 减少滚动（P1-4） | `tabs/tab_screener.py`、`tab_workflow.py` | 结果区核心结论在页面 1 屏内可见；参数区收进 expander 或侧栏 |

#### P2 — Nice to have

| ID | 需求 | 用户价值 | 改动文件 | 验收标准 |
|----|------|---------|---------|---------|
| **P2-1** | 择机引入 `streamlit-extras` 卡片/步骤/徽章，替换手搓 HTML | 可主题化、可维护（P2-3） | `ui/components.py:24-38,73-86,115-133,184-206` | 手搓 `unsafe_allow_html` 组件数下降 ≥50% |
| **P2-2** | 深色模式（`config.toml` 双主题或 `base="dark"` 变体） | 夜间友好（P2-4） | `.streamlit/config.toml`、`ui/theme.py` | 切换后无不可读文本/消失的边框 |
| **P2-3** | `segmented` 替代 `st.radio` 做模式切换 | 更紧凑（`tab_screener.py:325`、`tab_ai.py`） | `tabs/tab_screener.py`、`tab_ai.py` | 模式切换视觉更轻，宽度占用下降 |
| **P2-4** | 加入 lint（ruff）+ 最少 3 条 smoke test | 为后续改版提供回归网（P2-5/P2-6） | `pyproject.toml` / `ruff.toml`、`tests/`、`requirements.txt` | ruff 通过；3 个页面可被 `AppTest` 加载不报错 |
| **P2-5** | 补齐 `requirements.txt` | 环境可复现 | `requirements.txt` | 按代码 import 补全依赖，含新增组件库 |

### 4.6 UI 设计规范

#### 4.6.1 色板（**严格遵守中国股市配色：涨=红、跌=绿**）

| 语义 | Token | 色值 | 用法 |
|------|-------|------|------|
| 涨 / 正收益 / 看多 / 买入 | `UP` | `#E4393F` | 上涨 K 线、正收益、资金净流入、看多徽章、正向柱 |
| 跌 / 负收益 / 看空 / 卖出 | `DOWN` | `#2E9E44` | 下跌 K 线、负收益、资金净流出、看空徽章、负向柱 |
| 平 / 中性 / 无数据 | `FLAT` | `#8B98A5` | 中性徽章、无涨跌、禁用态 |
| 警示 / 观察 / 超买超卖 | `WARN` | `#F59E0B` | 观察级徽章、阈值提示、涨跌停提示 |
| 信息 / 信号 / 提示 | `INFO` | `#3B82F6` | 信息态、信号徽章、辅助序列 |
| 主色 / 交互高亮 / 主按钮 | `ACCENT` | `#1A6FE8` | 主按钮、选中态、focus ring、链接 |
| 主文本 | `TEXT` | `#1F2933` | 标题、正文、关键数值 |
| 次级文本 | `TEXT_2` | `#506173` | 说明、表格值、坐标轴标签 |
| 注脚 / 弱化 | `MUTED` | `#8795A1` | 注脚、时间戳、空态文案 |
| 卡片底 | `BG` | `#FFFFFF` | 卡片、面板、图表纸面 |
| 页面底 | `BG_APP` | `#F5F7FA` | 应用背景 |
| 分隔 / 描边 | `BORDER` | `#E3E8EE` | 卡片描边、表格线、分隔线 |
| 图表网格 | `GRID` | `#EEF2F6` | 网格线（仅 Y 轴） |

**序列色（多序列图，固定取色顺序）**
`COLORWAY = [UP, INFO, DOWN, WARN, #7C5CFC, #14B8A6, #F97316, #0EA5E9]` —— 落到 `config.toml` 的 `chartCategoricalColors`。

**连续/发散色板**
- 评分/动量热图（红=强，绿=弱）：`[[0, DOWN], [0.5, "#FFFFFF"], [1, UP]]`。
- 相关性 −1..1（红=正相关，绿=负相关）：`[[0, DOWN], [0.5, "#FFFFFF"], [1, UP]]` —— **注意当前代码用蓝↔红，需改为绿↔红以符合「红=正/强」的直觉**。
- 落到 `config.toml` 的 `chartDivergingColors`。

**硬性规则（写入团队约定）**
1. 「正 = 红、负 = 绿」是**唯一**语义，禁止出现「正 = 绿」的任何渲染路径。
2. 禁止在业务页面出现十六进制色值；一律从 `ui/theme.py` 导入 token。
3. 「好/坏」与「涨/跌」不同语义时（如回撤、风险），用 `WARN`/`FLAT` 或标注文字，**不复用** `UP`/`DOWN` 制造歧义。

#### 4.6.2 字号阶梯

| 层级 | 字号 | 字重 | 用途 |
|------|:---:|:---:|------|
| Display | 28px | 700 | 首屏大数字（如综合评分、总资产） |
| H1 页面头 | 20px | 700 | 页面标题 |
| H2 区块 | 16px | 600 | 卡片标题、区块小标题 |
| Body 正文 | 14px | 400 | 正文、表单标签 |
| Table/数值 | 13px | 400 | 表格、图表标签、指标名 |
| Caption 注脚 | 12px | 400 | 注脚、时间戳、提示 |

**数字一律 `font-variant-numeric: tabular-nums`**（现有 `theme.py:127-131` 已有此规则，保留并扩展到更多选择器）。
**中文优先字体栈**：`system-ui, -apple-system, 'PingFang SC', 'Microsoft YaHei', 'Segoe UI', sans-serif`（现有 `theme.py:40` 保留）。

#### 4.6.3 间距体系

基础单位 **4px**，可用阶梯：`4 / 8 / 12 / 16 / 24 / 32`（`ui/theme.py:43 SPACE` 已定义，需真正使用）。
- 卡片内边距：16px；卡片间距：12px；区块间距：24px；页面顶部留白：24px。
- 参数区与结果区间距：24px（用分隔或留白明确区分）。

#### 4.6.4 圆角与阴影

| Token | 值 | 用途 |
|-------|----|------|
| `RADIUS_SM` | 8px | 按钮、输入框、徽章（pill 用 999px） |
| `RADIUS` | 12px | 卡片、面板（现有值，保留） |
| `SHADOW_SM` | `0 1px 2px rgba(16,24,40,.06), 0 1px 3px rgba(16,24,40,.10)` | 卡片默认 |
| `SHADOW_MD` | `0 4px 12px rgba(16,24,40,.10)` | 悬浮/选中卡片 |

落到 `config.toml` 的 `baseRadius=8`、`buttonRadius=8`、`borderColor=#E3E8EE`、`showWidgetBorder=true`。

#### 4.6.5 组件规范

| 组件 | 规范 | 现状对应 |
|------|------|---------|
| **页面头 `page_header(title, desc, asof)`** | 标题(20/700) + 一句话说明(TEXT_2/13) + 右侧数据截至徽标；下方 24px 间距 | 新增（当前各页只有 `st.title` + `st.caption`） |
| **指标卡 `kpi_row`** | 白底 + 1px `BORDER` + `RADIUS` + 12/16 内边距；数值 tabular-nums；delta 红涨绿跌 | 已有 `utils.display_kpi_row` + `components.metric_cn`（需落地） |
| **参数区** | 统一收进 `st.expander("⚙️ 参数设置", expanded=False)` 或左侧栏；参数区与结果区间留 24px | 现状混杂（P1-4） |
| **结果区** | 顶部一行「结论卡」（1 句判断 + ≤3 条支撑），再表格/图表 | 已有 `components.conclusion_card`（仅 2 页用） |
| **空状态 `empty_state`** | 居中：48px 图标 + 标题(15/600) + 原因(13) + 可选行动按钮 | 已实现 `components.py:138`（需落地） |
| **加载态 `loading_state`** | ≤5s 用 `st.spinner`；>5s 用 `st.status("…（预计约 Ns）")` | 已实现 `components.py:151`（需落地） |
| **错误态 `error_retry`** | 顶部 `st.error` 摘要(≤120 字) + 重试按钮 | 已实现 `components.py:158`（需落地） |
| **图例/图表** | 图例水平置于底部居中；Y 轴网格、X 轴无网格；`hovermode="x unified"`；`dragmode="zoom"` | 已有 `ui/theme.py` 模板（改 `dragmode` 即可） |
| **徽章/标签** | pill：12px/600、圆角 999px、底色为语义色的 10% 透明度 | 已有 `components.badge`（保留语义，替换实现方式可选） |

#### 4.6.6 深色 / 浅色模式取舍

**建议：本次只做浅色单模式，把深色列为 P2。**
理由：① 单人自用，无需多主题切换；② 现有大量 `unsafe_allow_html` 内联色值（`ui/components.py` 5 处）与硬编码图表色，深色必然大面积失效，**先做浅色收敛、再谈深色**成本更低；③ 若要做，必须先把 token 全部变量化（P0-2），并借助 `config.toml` 的 `base="dark"` 变体 + `theme.fontFaces` 机制，而不是再写一套 CSS。

### 4.7 待确认问题（需用户拍板）

| # | 问题 | 选项 | 影响 |
|---|------|------|------|
| Q1 | 是否接受引入 **2~3 个第三方组件库依赖**（`streamlit-aggrid` 必需，`streamlit-extras` 可选）？ | A. 接受（推荐，本机自用无部署负担） / B. 只要纯 CSS 与官方配置（=方案 A） | 决定走 A 还是 B+ |
| Q2 | **侧边栏导航折叠**是否可接受把 17 页收进 4 个可折叠分组（分组名会改）？ | A. 接受（推荐） / B. 保留现有平铺与命名 | 直接影响 P0-6 |
| Q3 | **「回测参数」是否允许从全局侧边栏迁入回测页内**？将改变使用习惯（参数不再「全局常驻」）。 | A. 迁移（推荐，更清爽） / B. 保留全局 | 影响 P1-4 |
| Q4 | **「信号验证」与「策略模板 · 信号验证」两个页面的职责边界**是什么？是否合并？ | A. 合并为一页 / B. 保留两页但重命名 | P0-4 的最终命名方案 |
| Q5 | 默认落地页（打开软件后首先显示哪一页）？ | A. 新建「今日概览」页 / B. 「选股工作流」 / C. 「自选股」 | 决定 G2 首屏达标方式 |
| Q6 | **深色模式**是否在本轮范围内？ | A. 本轮不做（推荐） / B. 本轮一并做 | 影响 P2-2 与工作量 |
| Q7 | 是否允许为改版新增 **lint + 3 条 smoke test**（会新增 2 个配置文件）？ | A. 允许（推荐，后续改版有回归网） / B. 不要 | 影响 P2-4 与后续可维护性 |
| Q8 | 「相关性热图」配色：是否同意从当前**蓝↔红**改为**绿↔红**（与「红=强」统一）？ | A. 改为绿↔红（推荐，更一致） / B. 保留蓝↔红 | 影响 P0-2 色板落地 |

---

## 附录 A：证据索引（便于复核）

| 证据 | 位置 |
|------|------|
| 17 页 / 3 组导航定义 | `app.py:190-216` |
| 自建侧边栏导航（粗体分组 + page_link 平铺） | `ui/sidebar.py:68-77` |
| 侧边栏四段拼装（导航→全局控制→回测参数→推送设置） | `app.py:232-239` |
| 全局控制区（模式/搜索/快捷选股/最近访问） | `ui/sidebar.py:79-135` |
| 回测参数挤在侧边栏 + 折叠仍求值 | `ui/sidebar.py:138-207`（注释见 `:138-143`） |
| 回测页二级 gating | `tabs/tab1_backtest.py:19-21` |
| 页面名冲突 | `app.py:209` vs `app.py:210` |
| 主题仅 6 个基础键 | `.streamlit/config.toml:1-7` |
| 全局 CSS 仅覆盖字体+指标卡 | `ui/theme.py:117-141` |
| `dragmode="pan"` | `ui/theme.py:88` |
| 统一表格渲染器（未被调用） | `utils.py:312-341` |
| 着色列与排序互斥的自我说明 | `utils.py:296-298` |
| 统一组件定义（多处于闲置） | `ui/components.py:55,138,151,158,184` |
| 反向配色：年化收益正=绿 | `visualization/plotly_charts.py:127` |
| 反向配色：资金净额/ MACD 负红正绿 | `tabs/tab16_advanced.py:793,1086,1104` |
| 反向配色：MA 上方=绿 | `tabs/tab16_advanced.py:949` |
| 反向配色：融资净额负红正绿 | `tabs/tab12_northbound.py:339` |
| 反向配色 + 同文件矛盾 | `tabs/tab14_industry.py:239` vs `:334` |
| 一页 7 个 sub-tab | `tabs/tab16_advanced.py:1236-1252` |
| 一页 8 个 sub-tab | `tabs/tab15_database.py:622-624` |
| `st.dataframe` 共 68 处 | `tabs/*.py`（grep 全文） |
| 硬编码图表高度 | `tabs/tab16_advanced.py:122,145,274,311,370` |
| 空态/加载/错误各写各的 | `tabs/tab_workflow.py:376,398,411,445,478,558,588` 等 |

## 附录 B：参考链接

- Streamlit 配置与主题文档：https://docs.streamlit.io/develop/api-reference/configuration/config.toml
- OpenBB：https://github.com/OpenBB-finance/OpenBB
- freqtrade：https://github.com/freqtrade/freqtrade
- qlib：https://github.com/microsoft/qlib
- vnpy：https://github.com/vnpy/vnpy
- pythonstock/stock：https://github.com/pythonstock/stock
- STIP：https://github.com/cn-vhql/STIP
- streamlit-aggrid：https://github.com/PablocFonseca/streamlit-aggrid
- streamlit-extras：https://github.com/arnaudmiribel/streamlit-extras
- streamlit-elements：https://github.com/okld/streamlit-elements
- streamlit-option-menu：https://github.com/victoryhb/streamlit-option-menu
- StreamlitAntdComponents：https://github.com/nicedouble/StreamlitAntdComponents
- streamlit-navigation-bar：https://github.com/gabrieltempass/streamlit-navigation-bar
