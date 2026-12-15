"""
全局配置
"""
import os
from pathlib import Path

# 项目根目录
ROOT_DIR = Path(__file__).parent

# 数据缓存目录
DATA_DIR = ROOT_DIR / "data_cache"
DATA_DIR.mkdir(exist_ok=True)

# DuckDB 数据库路径
DB_PATH = DATA_DIR / "stock_system.duckdb"

# 回测默认参数
INITIAL_CASH = 1_000_000.0      # 初始资金
COMMISSION_RATE = 0.0003        # 佣金率 (万三；最低 5 元，见 backtest/broker.py)
STAMP_TAX = 0.0005              # 印花税 (卖出单边万五 = 0.05%，2023-08-28 起减半)
# 过户费：双向 0.01‰（2022-04-29 起）。2026-09-18 新增——此前完全未建模，
# 属回测成本被系统性低估的组成部分之一。
TRANSFER_FEE = 0.00001
# 滑点：默认 1 跳（≈0.1%）。
# ⚠️ 旧值 0.0001（0.01%）连一分钱都不到——A 股最小变动价位 0.01 元，
#    10 元股一跳即 0.1%。实测（25 只主板篮子）该低估会让高换手策略年化虚高 1~1.2pp，
#    低换手策略影响小。需要复现旧口径请用 COST_PROFILES 的「乐观」档。
SLIPPAGE = 0.001
DEFAULT_BENCHMARK = "000300"    # 默认基准 (沪深300)

# 无风险利率（年化）——夏普/Sortino 等风险调整指标的单一事实来源
# 改为 0.0 即让全库回到「不扣无风险利率」的基线（免代码回滚杠杆）
RISK_FREE_RATE = 0.03
TRADING_DAYS_PER_YEAR = 252

# 年化年限下限：至少按 1 个交易日计，防止 days==0 或极短区间导致幂次爆炸。
# 语义与 TRADING_DAYS_PER_YEAR（年化周期数）不同，故独立命名、勿混用。
MIN_YEARS_FLOOR = 1 / TRADING_DAYS_PER_YEAR

# 基准指数注册表：code -> (新浪市场限定符号, 中文名)
# ⚠️ 指数必须用**市场限定形式** sh000300 / sh000905，绝不用裸 6 位——
# 裸 6 位会与 daily_kline 个股主键冲突（如 000905 = 厦门港务，000300 易被当上证指数）。
# data/database.py 的 INDEX_SYMBOLS 直接引用本表，单一事实来源，避免两处硬编码不一致。
BENCHMARK_INDEXES = {
    "000300": ("sh000300", "沪深300"),
    "000905": ("sh000905", "中证500"),
}

# ── 交易成本档（UI 侧可选；同时供报告披露成本假设）──────────────────────────
# 目的：不再让「默认参数」里藏着一个乐观假设。档位名 -> {slippage, transfer_fee}
# ⚠️ 注意：percabs 修正（佣金真实按万三生效）是全局的，不属于任何档位。
#    因此这里的「乐观」档 = 低滑点 + 不含过户费，**无法复现修复前的历史数字**
#    （修复前佣金被 percabs bug 压成「每笔 5 元」，那是一个缺陷、刻意不再提供）。
COST_PROFILES = {
    "乐观（低滑点 + 无过户费，仅用于对比）": {"slippage": 0.0001, "transfer_fee": 0.0},
    "现实（1 跳 + 过户费）": {"slippage": 0.001, "transfer_fee": TRANSFER_FEE},
    "悲观（2 跳 + 过户费）": {"slippage": 0.002, "transfer_fee": TRANSFER_FEE},
}
DEFAULT_COST_PROFILE = "现实（1 跳 + 过户费）"

# ── 涨跌停 ST 分档制度 ──────────────────────────────────────────────────
# 2026-07-06 沪深北三所同步修订交易规则：主板 ST/*ST 涨跌幅由 ±5% 放宽至 ±10%。
# 来源：上交所/深交所《交易规则》修订，央视网 / 证券时报 / 中国经济网 2026-07 报道。
# 用途：backtest/limit.py 按成交日期分档，修正「历史 ST 股按 ±10% 高估可交易性」。
ST_LIMIT_REGIME_DATE = "2026-07-06"
ST_LIMIT_PCT_BEFORE = 0.05      # 2026-07-06 之前：主板 ST/*ST
ST_LIMIT_PCT_AFTER = 0.10       # 2026-07-06 起：主板 ST/*ST 与普通主板一致

# 数据源
DEFAULT_SOURCE = "akshare"      # akshare / yfinance

# 回测默认时间范围（同时供 CLI main.py:35-36 与 UI 侧边栏使用）
# ⚠️ 2026-09-18 修正：旧值 "2023-01-01"~"2024-12-31" 已被实测证明是「蜜罐窗口」——
#    该窗口年化收益约为全区间（2021-08 起）的两倍，样本外（2025-05-09~2026-09-17）衰减 4~9pp。
#    现改为覆盖本地库 daily_kline 的全数据范围；数据同步更新后应同步上调 DEFAULT_END。
DEFAULT_START = "2021-08-02"
DEFAULT_END = "2026-09-17"

# ────────────────────────── 通达信 (TDX) 本地数据 ──────────────────────────

# 通达信 vipdoc 候选路径（按顺序自动探测）
TDX_VIPDOC_CANDIDATES = [
    "C:/zd_zxzq_gm/vipdoc",
    "C:/中信证券至信版/vipdoc",
    "C:/new_zxzq/vipdoc",
]

# 手动指定的 vipdoc 路径（None=自动探测）
TDX_VIPDOC_PATH = None


# LLM API 配置持久化文件（不提交到 git）
LLM_CONFIG_FILE = DATA_DIR / "llm_config.json"


def get_tdx_vipdoc_path() -> Path | None:
    """返回通达信 vipdoc 目录路径。

    优先级：环境变量 ``STOCK_TDX_VIPDOC``（容器/跨平台挂载用，如 /vipdoc）
    → 手动配置 TDX_VIPDOC_PATH → Windows 本机候选路径自动探测。
    """
    env = os.environ.get("STOCK_TDX_VIPDOC")
    if env:
        p = Path(env)
        if p.exists():
            return p
    if TDX_VIPDOC_PATH:
        p = Path(TDX_VIPDOC_PATH)
        if p.exists():
            return p
    for candidate in TDX_VIPDOC_CANDIDATES:
        p = Path(candidate)
        if p.exists():
            return p
    return None
