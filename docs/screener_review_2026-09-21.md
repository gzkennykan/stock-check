# 选股机制科学性审查 + 功能补全建议

> 日期：2026-09-21　范围：`D:\stock_system re`　全库 HEAD = `ae6e246`
> 结论：**现有筛选机制不科学 —— 不是"不够精细"，而是验证链路整体失效。**
> 三套评分系统（值博率 / 多因子综合 / LightGBM 排序）**从未经过任何一次真实数据验证**，
> 且两个「验证器」本身都是坏的。以下每条都附 `file:line` 与我本人独立复现的数字。

---

## TL;DR

| 级别 | 结论 | 证据（我实测） |
|---|---|---|
| **P0-1** | 基准指数根本取不到 → 全部超额/Alpha/Beta/IR/TE **静默消失** | 库内 `000300` **0 行**；`_symbol_to_sina("000300")="sz000300"`；`sz000300`→`KeyError 'date'`、`sh000300`→`JSONDecodeError`；正确接口 `stock_zh_index_daily("sh000300")` → 5,997 行 ✅ |
| **P0-2** | 因子有效性回测**恒返回 0** | `2026-08-20`/`2026-09-10` × 5/10/20 日 → 全部 `top=0.00 bottom=0.00 spread=0.00 factor_valid=False` |
| **P0-3** | `IC_IR` 是**广播常数**（全表同一个数） | 6 个因子 IC_IR 全 = `-0.7`，`nunique()==1` |
| **P0-4** | `vol_20d` **含未来数据**且非 point-in-time | 同股三日期值几乎不变（17.43/18.40/17.43）；与正确 20 日波动相关 0.888、中位 49.84 vs 54.52 |
| **P0-5** | 后验证闭环**从未跑过** | `signal_records` = **0 行** |
| **P0-6** | 基本面筛选**只扫前 50 只**（必为沪市 600xxx） | `tabs/tab_screener.py:121-138` |
| **P1-1** | 无行业/市值/β 中性化 | 全仓 `neutral|中性化` 仅命中情绪文本 |
| **P1-2** | IC 只看**单日横截面**，符号剧烈翻转 | mom_5d：`+0.16 +0.23 +0.29 **-0.61** -0.08 +0.05 -0.15` |
| **P1-4** | 值博率实测是**大市值/流动性代理** | P1~P99 仅 33.9~86.6，无一只 ≥95；TOP15 全为大票 |

---

## 一、现状测绘（系统实际有什么）

- **20 个页面**（`app.py:314-341`），其中选股/排名相关 14 个。
- **3 套互相不通的评分系统**：
  1. `compute_upside_score`（`data/factors.py:361-466`）— 值博率，7 维实时快照加权
  2. `compute_composite_ranking`（`data/factors.py:246-358`）— 动量/波动/量/趋势/回撤 5 因子加权
  3. `train_lightgbm_ranker`（`data/ml_factors.py:334`）— ML 排序
  另有 `_compute_mtf_score`（`data/technicals.py:362`）多周期技术打分，未纳入任何排名。
- **2 套并列的权重入口**指向同一个 `compute_composite_ranking`：`tabs/tab_screener.py:290` 与 `tabs/tab16_advanced.py:62-65`。
- **筛选入口**：`smart_screen`（阈值型，1 个调用点）、`tab_workflow.py`（7 步选股工作流）、`tab16_advanced.py`（因子/行业/相关性/诊断/批量回测）。
- **死代码**：`data/screener.py:290 screen_stocks` → **0 调用点**；`get_top_capital_inflow` / `get_top_capital_outflow` → **各 0 调用点**。
- **9 张表全为空**：`financial_data` `industry_stocks` `industry_spot` `lhb_daily` `margin_data` `stock_news` `stock_profitability` `zt_pool_daily` `signal_records`。
  只有 `daily_kline`(6,111,805) `adjust_factor`(6,111,805) `xdxr_event`(203,915) `fund_flow_daily`(145,039) `ml_factor_cache`(41,449) `stock_info`(5,872) `northbound_flow`(2,725) `watchlist`(4) 有数据。

**一句话**：一个页面很多、评分很多、但**没有任何一处告诉过你"这个分数准不准"**的系统。

---

## 二、P0：致命缺陷（验证链路断了）

### P0-1　基准指数取不到，所有「超额/Alpha/Beta」静默蒸发

**根因（两处，都是前缀映射把指数当个股）**

- `data/fetcher.py:13-19` 与 `data/database.py:655-664`：`_symbol_to_sina` 只看首位数字，
  `"0"` 开头 → `sz…`。于是 `000300`（沪深300）→ `sz000300`（错，应为 `sh000300`）。
- 更本质：**新浪的 A 股日线接口根本不服务指数**，即便前缀正确也拿不到。

**我的实测**

```
_symbol_to_sina('000300') → fetcher=sz000300   database=sz000300   ← 错
库内 daily_kline WHERE symbol='000300'  → 0 行
库内 '000905' → 1,242 行（= 厦门港务，不是中证500）
库内 '000001' → 1,247 行 最新 2026-09-21 close=11.73（= 平安银行，不是上证指数）✓
ak.stock_zh_a_daily('sz000300') → KeyError: 'date'
ak.stock_zh_a_daily('sh000300') → JSONDecodeError: No value to decode
ak.stock_zh_index_daily('sh000300') → (5997, 6)  末行 2026-09-21 close=4539.565   ← 这才是正解
```

**影响面（3 处 UI + 1 处验证）**

- `backtest_utils.py:126-141`：`fetch_benchmark` 抛错被 `except Exception: pass` **吞掉**。
- `backtest_utils.py:239-242`：`display_benchmark_metrics(bm)` 在 `bm is None` 时 **直接 return**。
  → 超额收益 / Alpha / Beta / 信息比率 / 跟踪误差 / 基准累计 / 基准年化 **整行 8 个指标静默消失**，
  用户看到的是"这一行本来就没有"，而不是"出错了"。
- 调用点：`backtest_utils.py:127`、`tabs/tab2_compare.py:55`、`tabs/tab11_portfolio.py:267`。
- `data/signal_tracker.py:79,84-87`：`get_kline("000300")` 返回空 → `bm_ret = None` → `excess_return` 恒 None
  → 信号验证页的「平均超额%」「超额胜率%」**恒为空**。

### P0-2　因子有效性回测恒返回 0（`factor_valid` 永远 False）

`data/signals.py:207-224`：

```sql
FIRST_VALUE(close) OVER (PARTITION BY symbol ORDER BY trade_date
    ROWS BETWEEN CURRENT ROW AND {period} FOLLOWING)  AS future_close
...
WHERE trade_date = ?
```

窗口的**第一行就是当前行**，而取数行恰好又是 `trade_date = ?` → `future_close ≡ close` → 收益恒 0。

**我的实测**（`backtest_factor_returns`）

```
end_date=2026-08-20 → 5d/10d/20d: top=0.0 bottom=0.0 spread=0.0 factor_valid=False
end_date=2026-09-10 → 5d/10d/20d: top=0.0 bottom=0.0 spread=0.0 factor_valid=False
```

**修法**：`LAST_VALUE(...)`（或更直接 `LEAD(close, {period}) OVER (PARTITION BY symbol ORDER BY trade_date)`，
并去掉 `ROWS BETWEEN` 子句）。顺带注意 `e = end_date + period + 10 天` 是**日历日**近似，应按**交易日**取。

### P0-3　`IC_IR` 是一个广播常数

`data/ml_factors.py:294-300`：

```python
ic_vals = pd.to_numeric(ic_df[sort_col], ...)   # ← 这是一列「每个因子一个 IC」
ic_std  = ic_vals.std()                          # ← 跨因子离散度，不是跨时间
ic_df["IC_IR"] = round(ic_vals.mean() / ic_std, 2)   # ← 标量，广播到每一行
```

**我的实测**：6 个因子的 `IC_IR` 全 = `-0.7`，`nunique()==1`。
IC_IR 的标准定义是 `mean_t(IC_t) / std_t(IC_t)`（**沿时间轴**），这里算的是沿因子轴，且只算了一个数。

### P0-4　`vol_20d` 含未来数据，且不是 point-in-time ⚠️ 我新发现，两份子报告都没抓到

`data/ml_factors.py:148-160`：

```sql
WITH rets AS (
    SELECT symbol, (close - LAG(close,1) ...) AS ret
    FROM daily_kline WHERE trade_date >= ?     -- base2 = end_date - 100 天
)                                              -- 🔴 没有 trade_date <= end_date 上界
SELECT symbol, STDDEV_SAMP(ret)*SQRT(252)*100 AS vol_20d
FROM rets GROUP BY symbol HAVING COUNT(*) >= 15
```

窗口从 `end_date-100天` **一路延到库内最新日**（今天 2026-09-21）。

**我的实测**

```
同一只股票在三个 end_date 的 vol_20d（几乎不变，因为窗口尾部固定在库最新日）：
  000001:  08-03=17.4287   09-10=18.3973   05-15=17.4323
  600519:  08-03=22.6257   09-10=23.4676   05-15=22.6258
  300750:  08-03=37.8255   09-10=38.1572   05-15=38.1879
与「真正截止 end_date 的 20 日年化波动」：相关 0.888，模块中位 49.84 vs 正确 54.52
IC_5d：模块 0.7239  vs  正确 0.6418   （前视把 IC 抬高了 0.08）
```

**两个后果**：
1. 名为 `vol_20d`，对 `end_date=2026-05-15` 实际是 **≈150 日波动**（窗口长度随运行日漂移）→ **标签造假**；
2. **同一回测在不同日期重跑会得到不同因子值** → 研究结果**不可复现**。

> 对照：主因子查询（`ml_factors.py:82-142`）与 RSI（`:165-184`）都是行相对窗口，**point-in-time 正确**。
> 所以这是 `vol_20d` 一个聚合查询的锅，不是设计性错误 —— 好修，但必须修。

### P0-5　后验证闭环从未跑过

`signal_records` = **0 行**。
意味着「📝 记录信号（用于后验证）」按钮从未被点击，`tabs/tab_signal_validation.py` 永远显示"暂无信号记录"。
→ **值博率 / 多因子综合 / ML 排序三套评分，没有任何一次被真实数据检验过。**
这不是"验证结果不好"，是**没有验证**。

### P0-6　基本面筛选只扫前 50 只，且必然只扫沪市主板

`tabs/tab_screener.py:121-138`：

```python
for _, row in result.head(50).iterrows():        # 🔴 只取前 50 行
    fdata = fetch_financial_indicators(code)     #    且逐只走网络
...
result = result.merge(fin_df, on="code", how="inner")   # 🔴 inner join → 结果集 ≤50
```

而 `result` 此刻的顺序 = `get_combined_data()` 的 `(市场序, 代码)` 排序（`data/screener.py:590-593`，上海=0）。
→ 用户一旦勾选任一基本面条件（ROE/毛利率/增速/负债率/净利率），
**全市场 5,000+ 只被静默压缩成"沪市 600xxx 前 50 只"**，页面无任何提示。

---

## 三、P1：方法论缺陷（就算 P0 修好，机制本身也不成立）

### P1-1　完全没有中性化

全仓 grep `neutral|中性化|行业中性|市值中性`：**4 处命中，全在 `data/sentiment.py` 的情绪标签里**（positive/neutral/negative），
没有一处是因子中性化。`compute_composite_ranking` 只是 5 个因子百分位排名的加权和（`data/factors.py:338-355`）。

**我做了 β 中性化的对照实验**（按前 60 日估 β，`r_adj = r_i - β_i · r_mkt`）：

```
|IC| 均值：原始 0.2522 → 中性 0.2141（mom_5d）；2026-08-03 仍为 0.56
```

→ **结论要诚实：β 中性化不是这些异常 IC 的主因**（我原先的假设被自己的实验证伪了）。
但「没有中性化」这件事本身仍然成立，且**行业/市值中性化的缺失**在 `P1-4` 里已经造成了实质后果。

### P1-2　IC 只算单日横截面，符号剧烈翻转 → 单期 IC 不可用

`compute_factor_ic` 输出「一个因子一行」（`ml_factors.py:262-282`），没有 IC 时间序列，
所以既算不出真正的 IC_IR，也算不出 IC 衰减、因子换手率。

**我实测 7 个日期的 5 日 IC**

| 日期 | mom_5d | mom_20d | mom_60d | rsi_14 | vol_20d | dist_20d_high |
|---|---|---|---|---|---|---|
| 2026-05-15 | +0.161 | +0.197 | +0.176 | +0.177 | +0.292 | -0.133 |
| 2026-06-15 | +0.226 | +0.198 | +0.310 | +0.124 | +0.388 | -0.013 |
| 2026-07-15 | +0.292 | +0.061 | -0.319 | +0.248 | -0.468 | -0.397 |
| **2026-08-03** | **-0.605** | **-0.607** | -0.026 | **-0.639** | **+0.724** | **+0.702** |
| 2026-08-20 | -0.082 | -0.064 | -0.145 | -0.028 | +0.140 | +0.128 |
| 2026-09-01 | +0.049 | +0.034 | -0.040 | +0.071 | +0.002 | -0.107 |
| 2026-09-10 | -0.147 | -0.150 | -0.200 | -0.207 | +0.348 | +0.204 |

`|IC|` 达 **0.15~0.72** —— 而系统自己的说明写着「|IC| > 0.05 优秀」（`tabs/tab_ml.py:70`）。

**我逐条排除了常见解释**（全部为我自己跑出来的否证）：

| 假设 | 检验 | 结果 |
|---|---|---|
| 是数据/因子表日期错 | 三个 end_date 的因子值是否相同 | **不同**（000001 mom_5d: 4.59 / -0.25 / -2.74）→ 日期正确，假设否 |
| 是次新股/新股首日 | 剔除近 90 日上市 | IC 不变（-0.6053 → -0.6053）→ 否 |
| 是极值主导 | 前向收益 ±20% 截尾 | IC 不变（-0.6053 → -0.5840）→ 否 |
| 是 β 暴露 | β 中性化 | 仅 0.2522→0.2141 → 不是主因 |
| 是计算错误 | **用原始价格矩阵独立复算** | 过去5日 vs 未来5日相关 = **-0.6138**（模块 = -0.6053），且 `mom_5d` 与独立复算相关 **+1.0000** → **数据本身就是这样，模块没算错** |

**结论**：2026-08-03 那一期是「市场 5 日 +8.05%、中位 +4.23%、右偏到 P99 +41%」的极端普涨行情，
前期强势股集体滞涨 → 短周期反转效应被放大到 IC=-0.61。
**这不是 bug，是"用单日横截面 IC 下结论"这件事本身不成立**：
7 期里符号翻了 5 次，任何单期数字都能被反向解读。**必须做多期平均 + IC 序列**。

### P1-3　权重是手拍定值

`data/factors.py:271-277`：`momentum .30 / volatility .15 / volume .20 / trend .20 / drawdown .15`。
无标定依据、无共线性诊断（动量与趋势、波动与回撤高度相关）、无 IC 加权、无正则化。
值博率的 7 个权重同样是硬编码（`data/factors.py:363-364` 与页面 caption 一致，但都无出处）。

### P1-4　「值博率」实测是大市值/流动性代理，不是"上涨概率"

**我的实测**（5,549 只实时快照，`data_cache/_combined_cache.csv`）

```
分布：均值 62.33  标准差 12.06  P1 33.9  P25 53.7  P50 62.1  P75 71.6  P99 86.6  最大 94.5
     → 有效区分区间只有约 34~87（满量程 100 用不满），≥95 分：0 只
量纲：capital_inflow 中位 4.81e7、P90 3.59e8
     inflow_score = log10(x+1)/9*27 → 中位股已拿 23.0/27 分 → 全市场动态范围仅 ~4 分
TOP15 全部是大市值/热门：东方财富 中信证券 万华化学 新华保险 沪电股份 华鲁恒升 …
```

**两个内伤**：
1. **27 分的资金流入项 ≈ 大市值代理** —— 一只小盘股再好的形态也拿不到这 27 分。
2. **同一评分内两套相反哲学**：`涨幅合理性` 给 0~3% 满分 16 分、≥8% 仅 2 分（**反动量**），
   而 `资金流入` 27 分奖励资金追捧（**动量**）→ 涨停股只有 2 分，
   但系统同时有独立的涨停池/龙虎榜页面在推荐它们。

### P1-5　幸存者偏差（已自认，未修）

三处页面已自打免责声明：`tabs/tab_screener.py:268`、`tabs/tab_performance.py:21`、`tabs/tab_ml.py:301`。
所有横截面都来自**当前仍在交易的** `daily_kline`，退市股缺席 → 历史收益系统性高估。

### P1-6　重复与死代码

- `data/screener.py:290 screen_stocks` → 0 调用点（`smart_screen` 完全取代它）
- `get_top_capital_inflow` / `get_top_capital_outflow` → 0 调用点
- `compute_composite_ranking` 两个权重入口（`tab_screener` / `tab16_advanced`）→ 同一算法两套 UI，权重可不同 → 用户两次看到不同排名

---

## 四、要补什么（能力缺口）

### A. 验证与排名（最高优先）

1. **单一因子库 + 单一入口**：一个 `factors/` 注册表，每个因子带 `as_of`、方向、来源、版本号；所有评分只能从这里取因子。
2. **真正的因子验证器**：多期 IC 序列 → `IC均值 / IC_IR(沿时间) / IC衰减(1/5/10/20/60) / 换手率 / 分层单调性`（1~10 层，不是 3 组）。
3. **point-in-time 因子物化**：`ml_factor_cache` 已经存在（41,449 行），扩成 `(as_of_date, symbol, factor)` 维表，禁止任何「窗口无上界」的聚合。
4. **基准指数入库**：`sh000300`(沪深300) / `sh000905`(中证500) / `sh000852`(中证1000) / `sh000985`(中证全指)，用 `ak.stock_zh_index_daily`；
   同时把 `000001/000300/000905` 这类指数代码从**个股空间**彻底剔除（现在库里 `000905` 是厦门港务）。
5. **中性化层**：行业（申万一级）+ 市值（ln 总市值）+ β 三档可选，默认开启行业+市值。
6. **walk-forward / 滚动样本外验证器**（目前不存在）。
7. **交易约束**：涨跌停不可成交、停牌、印花税/佣金/滑点、容量（按成交额比例）。

### B. 数据补全

8. 退市股与历史指数成分（解幸存者偏差）—— 需引入外部数据源。
9. 财务 **point-in-time**（报告期 + **公告日**），现在 `financial_data` 表是空的、走实时 API → 天然前视。
10. 行业 **point-in-time**（`ak.stock_industry_clf_hist_sw` 自带 `update_time`，可做时序；现在 `industry_stocks` 空表）。
11. ✅ 复权链路已解决（前复权价 + 本地除权事件，本轮已完成）。

### C. 产品闭环

12. **让闭环真的转起来**：选股结果 → 一键入自选 / 一键回测 / 一键记录信号，三处打通。
13. **每日自动记录 TOP-N 信号**：加进 `StockSystemDailySync` 的流程（一步），否则 `signal_records` 永远 0 条。
14. 结果页显式标注**数据口径**：实时快照 vs 历史 K 线、数据日期、样本数。
15. **消灭静默失败**：现在 `except Exception: pass`（`backtest_utils.py:140`）+ `if bm is None: return`（`:241`）
    把"基准取不到"变成了"没有这一行"。改成显式提示 + 降级说明。

### D. 工程护栏

16. **把本次 P0 全部写成回归测试**：
    - `assert daily_kline` 中 `000300/000905(指数)` 存在且 `close > 1000`
    - `assert backtest_factor_returns(...).spread.abs().sum() > 0`
    - `assert compute_factor_ic(...)["IC_IR"].nunique() > 1`
    - `assert vol_20d(end_date=d1)` 与 `vol_20d(end_date=d2)` 对同一只股票**不同**（point-in-time）
    - `assert smart_screen` 基本面筛选后行数不受 50 硬上限影响
17. 删掉死代码 `screen_stocks` / `get_top_capital_inflow/outflow`，`compute_composite_ranking` 收敛到一个权重入口。

---

## 五、建议路线（请挑一个）

**Step 1 — 止血（1 轮，改动集中在 5 个文件）**
修 P0-1 基准入库 + 三处取数改指 `stock_zh_index_daily`；修 P0-2 `FIRST_VALUE→LEAD`；
修 P0-3 `IC_IR` 改沿时间轴（需要多期 IC，可先退化为"单期不显示 IC_IR"而不是显示错数）；
修 P0-4 `vol_20d` 加 `trade_date <= end_date`；修 P0-6 去掉 `head(50)`；
加 P0-5 每日自动记录信号。**同时补齐 D-16 的 5 条回归测试**（本轮验收标准 = 测试全绿 + 页面能看见基准行）。

**Step 2 — 把"科学"补上（2~3 轮）**
单一因子库（A-1）→ 多期 IC 序列 + 分层单调性（A-2）→ PIT 物化（A-3）→ 中性化（A-5）→ walk-forward（A-6）。

**Step 3 — 数据补全与产品闭环（与外部数据源有关，工期取决于源）**
退市股/PIT 财务/PIT 行业（B-8~10）+ 闭环打通（C-12~15）。

---

## 六、需要你拍板的问题

1. **基准**：只补沪深300+中证500，还是把 中证1000/中证全指 一起入库？（影响小盘股选股的参照基准）
2. **评分哲学**：值博率里「涨幅合理性(反动量)」与「资金流入(动量)」的矛盾，要保留双向、还是拆成两个独立评分（顺势分 / 埋伏分）？
3. **中性化默认档**：行业+市值中性化作为默认开启，还是保留"原始分 + 中性分"双视图？
4. **Step 1 是否现在就动手**（我按你确认的方案改，改完给回归测试结果 + 页面截图证据）。

---

## 附录：本次复核的可复现命令

```bash
PY="C:/Users/Administrator/AppData/Local/Programs/Python/Python312/python.exe"

# P0-1 基准缺失 + 前缀映射错误
$PY -c "from data.fetcher import _symbol_to_sina as f; print(f('000300'))"     # → sz000300
$PY -c "import duckdb;c=duckdb.connect('data_cache/stock_system.duckdb',read_only=True);print(c.execute(\"select count(*) from daily_kline where trim(symbol)='000300'\").fetchone())"   # → (0,)

# P0-2 因子回测恒 0
$PY -c "from data.signals import backtest_factor_returns as f;print(f('composite',end_date='2026-08-20',periods=[5,10,20]))"

# P0-3 IC_IR 广播常数
$PY -c "from data.ml_factors import compute_all_factors as A, compute_factor_ic as C;f=A('2026-08-20');ic=C(f,forward_periods=[5]);print(ic['IC_IR'].nunique())"   # → 1

# P0-4 vol_20d 非 point-in-time（同一只股票三日期值几乎不变）
$PY -c "from data.ml_factors import compute_all_factors as A;print([A(d).set_index('symbol').loc['000001','vol_20d'] for d in ('2026-05-15','2026-08-03','2026-09-10')])"

# P0-5 闭环从未运行
$PY -c "from data.database import get_connection;c=get_connection(read_only=True);print(c.execute('select count(*) from signal_records').fetchone())"   # → (0,)
```

> 本稿所有数字均由我本人独立复现，未采信子 agent 汇报。
> 其中 **P0-4（vol_20d 前视）与 P0-6（基本面筛选截断 50 只）是本次新发现**，两份子报告均未提及。

---

# 修复记录（2026-09-21 晚）

提交：**`b18efea`**（6 项 P0 + 评分拆分）、**`87f775d`**（行业+市值中性化）。
测试：**46 → 84 passed**（`--junitxml` 权威报告：0 failed / 0 error / 0 skipped）。

## 用户拍板的 4 项决策

| # | 决策 | 落地方式 |
|---|---|---|
| 1 | 基准**只补沪深300 + 中证500** | `config.BENCHMARK_INDEXES` 注册表；`tools/build_index_daily.py` 从注册表读，不硬编码两遍 |
| 2 | 值博率**拆成顺势分 / 埋伏分** | `compute_trend_score` / `compute_ambush_score`；`compute_upside_score` 降级为 deprecated 别名；筛选页拆成 🚀顺势榜 / 🪤埋伏榜 |
| 3 | **默认开启**行业+市值中性化 | `neutralize` 参数默认 `True`；筛选页勾选框默认勾选，并可随时关掉 |
| 4 | 立即动手 | 本记录 |

## P0 修复前后对照（均为我本人实测）

| 缺陷 | 修前 | 修后 |
|---|---|---|
| P0-1 | 库内 `000300` **0 行**；`fetch_benchmark` 恒空 → 3 处 UI 整行 8 个指标无声消失 | 独立 `index_daily` 表：sh000300 = **5,997 行**、sh000905 = **5,276 行**，最新 2026-09-21；末值 4539.565 / 7850.48 |
| P0-2 | `spread=0.00 factor_valid=False`（2 日期 × 3 周期全 0） | T+20 `top 0.44 / bottom 0.38 / spread +0.06 / factor_valid=True` |
| P0-3 | 6 个因子 `IC_IR` 全 `−0.7`，`nunique()==1` | 单期 `IC_IR` 全 NaN；7 期 `mom_5d` `IC_5d=−0.0150`、`IC_IR_5d=−0.0490`、`n_dates=7` |
| P0-4 | 同股三日期 `vol_20d` 几乎不变（17.43/18.40/17.43） | 与 pandas 独立复算**逐位相同**（000001 @2026-08-20 = 17.4614）；缓存版本 v1→v2 |
| P0-5 | `signal_records` **0 行** | **400 行**（2 日期 × top100 + bottom100）；`factor_top` 均分 86.0 vs `factor_bottom` 17.1 |
| P0-6 | 勾任一基本面条件即静默截断到 ≤50 只且必为沪市 | `FIN_SCAN_LIMIT=500`，先排序再截断；截断 / 未选排序 / 取数失败三者均显式可见 |

评分拆分与中性化（对 P1-1 / P1-4 的回应）：

| 指标 | 旧 `compute_upside_score` | 新分（原始） | 新分（中性化后） |
|---|---|---|---|
| P1~P99 有效区间 | 33.9 ~ 86.6（无一只 ≥95） | 跨度 **75.8** / 65.5 | 铺满 0~100 |
| `corr(分, log10(市值))` 顺势分 | — | +0.1121 | **+0.0060** |
| 行业哑变量 R² 顺势分 | — | 0.1037 | **0.0012** |
| TOP15 大市值占比 | 全是大票 | 1/15 · 2/15 | 0/15 · 3/15 |
| 两分相关 / TOP15 交集 | 单个混合分 | −0.778 / 0 | −0.767 / 0 |

## 🔴 闭环首次出数——结论对系统不利，原样记录

`summarize_validation(forward_days=(5,20))` 第一次有「平均超额%」「超额胜率%」
（这同时证明基准链路已修好）：

| 来源 | 周期 | 样本 | 命中率% | 平均收益% | 平均超额% | 超额胜率% |
|---|---|---|---|---|---|---|
| factor_top | T+5 | 200 | 35.0 | −1.30 | **−2.12** | 27.0 |
| factor_bottom | T+5 | 201 | 77.0 | +3.22 | **+2.40** | 68.0 |
| factor_top | T+20 | 200 | 22.2 | −3.31 | −0.43 | 36.4 |
| factor_bottom | T+20 | 201 | 45.5 | +1.82 | +4.70 | 61.6 |

**在 2026-08-20 这一天，综合分是反向的**：排名最高的 200 只 T+5 平均超额 −2.12%，
排名最低的 201 只反而 +2.40%。

⚠️ **样本只有 1 个交易日**（2026-09-21 无前向数据，已被正确丢弃），**不能据此宣判评分系统无效**。
但这个结果与独立算出的 IC 完全一致 —— 2026-08 动量因子整体反向（`mom_5d` 的 5 日 IC 从
+0.16 一路翻到 −0.61）。**这正是 P1-2「必须做多期平均、不能拿单日下结论」的实证。**

## 剩余待办（按优先级）

1. **P1-2 多期 IC 序列已就位**（`compute_factor_ic_series`，7 期已跑通），下一步应把它接进
   验证页并作为评分权重的再定依据 —— 单期 IC 不可用已实证。
2. **P1-3 权重仍是手拍**：现在有了多期 IC 与 IC_IR，可以据此重定权（而不是继续拍）。
3. **P1-5 幸存者偏差**：`daily_kline` 无退市股 → 所有历史回测天然偏乐观。
4. **财务前视**（`fundamental.py::_parse_sina_abstract` 不带报告期）与**行业前视**
   （`industry_stocks` 无日期维度）—— 中性化模块已注明受此限制。
5. **walk-forward 验证器**仍不存在（P2）。
6. 死代码 `screen_stocks` / `get_top_capital_inflow/outflow`（各 0 调用点）；
   UI 落地率低（`page_header` 1 页 / `render_table` 2 页 / 裸 `st.dataframe` 65 处）。

## 工程护栏（本轮新增，防这类问题再发生）

- `tests/test_no_shadowing.py`：AST 扫**全仓 87 个模块**查顶层 def/class 重名遮蔽，
  并自带**自我证伪**用例（人为造重复必须被抓到），防止护栏退化成空操作。
  起因：本轮真实踩到 `compute_trend_score` 同名遮蔽导致 `compute_composite_ranking` 崩溃，
  而**当时 61 个测试全绿**——因为没有任何一个测试真的调用那个函数。
- `tests/test_neutralize.py`：**证伪型**用例人为造出「分数 = 行业效应 + 市值效应 + 噪声」，
  要求中性化后行业 R² < 0.01、|corr| < 0.05；若 `neutralize_score` 退化为空操作，它必然失败。
- `tests/test_record_daily_signals.py`：断言表内成员集合**等于**当前排名口径（比集合而非行数，
  行数对但成员错的漂移抓不到）。
- AppTest 断言从「无异常」加强为「真的渲染出表格 / subheader / caption」
  （`assert len(at.exception) == 0` 是橡胶图章：页面静默跳过时它恒成立）。
- 全部库相关测试在库被应用独占时**精确识别锁异常后 skip**，绝不 `except Exception: skip`。
