# -*- coding: utf-8 -*-
"""策略注册表 —— 单一权威来源（single source of truth）。

新增一个策略**只需改这一处**：在 ``STRATEGIES`` 里加一条，下游 5 个消费点
（``app.py`` 的 ``STRATEGY_MAP``、``ui/sidebar.py`` 的参数表单、``tabs/tab2_compare``、
``tabs/tab16_advanced``、``main.py`` 以及 ``tabs/tab3_optimize``）全部派生自本表。

每个条目字段::

    id            稳定标识（CLI ``--strategy`` 用，小写 snake_case）
    label         显示名（UI 下拉框文本，与历史 ``STRATEGY_MAP`` 键逐字一致）
    cls           策略类
    params_schema 侧边栏「策略参数」控件规格（key/label/default/min/max/step）
    opt_params    tab3_optimize 的可优化参数定义

🔴 保序：``STRATEGIES`` 的顺序 == 历史 ``app.py`` ``STRATEGY_MAP`` 的键顺序。
   改顺序会改变侧边栏下拉框的展示顺序。

🔴 ``params_schema`` 的 ``label`` / ``default`` / ``min`` / ``max`` / ``step``
   必须与（重构前的）``ui/sidebar.py`` if/elif 链中的控件逐字一致，
   否则属于用户可见行为变更。控件类型由 ``default`` 的 Python 类型决定
   （``float`` → float 控件；``int`` → int 控件）；当前 8 个策略均为
   ``st.number_input``，无 ``selectbox`` 控件，故无需 ``"type": "select"``。

``params_schema`` 是 ``cls.params`` 的**子集**：只暴露 UI 需要调节的参数
（风控/日期等由 sidebar 的统一区块负责）。KDJ 的 ``period_dslow`` 即属此类——
策略声明了它，但历史侧边栏从不暴露，故不进入 schema。
"""
from __future__ import annotations

from .atr_strategy import ATRStrategy
from .bollinger import BollingerStrategy
from .donchian import DonchianStrategy
from .kdj import KDJStrategy
from .ma_cross import MACrossStrategy
from .macd_strategy import MACDStrategy
from .rsi_strategy import RSIStrategy
from .triple_ma import TripleMAStrategy

STRATEGIES: list[dict] = [
    {
        "id": "ma_cross",
        "label": "双均线 (MA Cross)",
        "cls": MACrossStrategy,
        "params_schema": [
            {"key": "fast_period", "label": "快线周期", "default": 5, "min": 2, "max": 30, "step": 1},
            {"key": "slow_period", "label": "慢线周期", "default": 20, "min": 10, "max": 60, "step": 1},
        ],
        "opt_params": [
            {"name": "fast_period", "label": "快线周期", "type": "int", "min": 2, "max": 30, "default": 5},
            {"name": "slow_period", "label": "慢线周期", "type": "int", "min": 10, "max": 60, "default": 20},
        ],
    },
    {
        "id": "macd",
        "label": "MACD",
        "cls": MACDStrategy,
        "params_schema": [
            {"key": "fast_period", "label": "快线", "default": 12, "min": 6, "max": 20, "step": 1},
            {"key": "slow_period", "label": "慢线", "default": 26, "min": 20, "max": 40, "step": 1},
            {"key": "signal_period", "label": "信号线", "default": 9, "min": 5, "max": 15, "step": 1},
        ],
        "opt_params": [
            {"name": "fast_period", "label": "快线", "type": "int", "min": 6, "max": 24, "default": 12},
            {"name": "slow_period", "label": "慢线", "type": "int", "min": 20, "max": 52, "default": 26},
            {"name": "signal_period", "label": "信号线", "type": "int", "min": 5, "max": 15, "default": 9},
        ],
    },
    {
        "id": "rsi",
        "label": "RSI 超买超卖",
        "cls": RSIStrategy,
        "params_schema": [
            {"key": "rsi_period", "label": "RSI 周期", "default": 14, "min": 5, "max": 30, "step": 1},
            {"key": "oversold", "label": "超卖阈值", "default": 30, "min": 15, "max": 40, "step": 1},
            {"key": "overbought", "label": "超买阈值", "default": 70, "min": 60, "max": 90, "step": 1},
        ],
        "opt_params": [
            {"name": "rsi_period", "label": "RSI 周期", "type": "int", "min": 5, "max": 30, "default": 14},
            {"name": "oversold", "label": "超卖阈值", "type": "int", "min": 15, "max": 45, "default": 30},
            {"name": "overbought", "label": "超买阈值", "type": "int", "min": 60, "max": 90, "default": 70},
        ],
    },
    {
        "id": "bollinger",
        "label": "布林带 (Bollinger)",
        "cls": BollingerStrategy,
        "params_schema": [
            {"key": "period", "label": "布林带周期", "default": 20, "min": 5, "max": 50, "step": 1},
            {"key": "devfactor", "label": "标准差倍数", "default": 2.0, "min": 1.0, "max": 4.0, "step": 0.5},
        ],
        "opt_params": [
            {"name": "period", "label": "布林带周期", "type": "int", "min": 5, "max": 50, "default": 20},
            {"name": "devfactor", "label": "标准差倍数", "type": "float", "min": 1.0, "max": 4.0, "default": 2.0, "step": 0.5},
        ],
    },
    {
        "id": "triple_ma",
        "label": "三均线 (Triple MA)",
        "cls": TripleMAStrategy,
        "params_schema": [
            {"key": "fast_period", "label": "快线周期", "default": 5, "min": 2, "max": 15, "step": 1},
            {"key": "mid_period", "label": "中线周期", "default": 20, "min": 10, "max": 30, "step": 1},
            {"key": "slow_period", "label": "慢线周期", "default": 60, "min": 30, "max": 90, "step": 1},
        ],
        "opt_params": [
            {"name": "fast_period", "label": "快线周期", "type": "int", "min": 2, "max": 15, "default": 5},
            {"name": "mid_period", "label": "中线周期", "type": "int", "min": 10, "max": 30, "default": 20},
            {"name": "slow_period", "label": "慢线周期", "type": "int", "min": 30, "max": 90, "default": 60},
        ],
    },
    {
        "id": "kdj",
        "label": "KDJ",
        "cls": KDJStrategy,
        "params_schema": [
            {"key": "period", "label": "KDJ周期", "default": 9, "min": 5, "max": 20, "step": 1},
            {"key": "period_dfast", "label": "K值平滑", "default": 3, "min": 2, "max": 5, "step": 1},
            {"key": "upper", "label": "超买区", "default": 80, "min": 60, "max": 90, "step": 1},
            {"key": "lower", "label": "超卖区", "default": 20, "min": 10, "max": 40, "step": 1},
        ],
        "opt_params": [
            {"name": "period", "label": "KDJ 周期", "type": "int", "min": 5, "max": 20, "default": 9},
            {"name": "period_dfast", "label": "K值平滑", "type": "int", "min": 2, "max": 5, "default": 3},
            {"name": "upper", "label": "超买区", "type": "int", "min": 60, "max": 90, "default": 80},
            {"name": "lower", "label": "超卖区", "type": "int", "min": 10, "max": 40, "default": 20},
        ],
    },
    {
        "id": "donchian",
        "label": "唐奇安通道 (Donchian)",
        "cls": DonchianStrategy,
        "params_schema": [
            {"key": "period", "label": "通道周期", "default": 20, "min": 10, "max": 60, "step": 1},
        ],
        "opt_params": [
            {"name": "period", "label": "通道周期", "type": "int", "min": 10, "max": 60, "default": 20},
        ],
    },
    {
        "id": "atr",
        "label": "ATR动态跟踪",
        "cls": ATRStrategy,
        "params_schema": [
            {"key": "fast_period", "label": "快线周期", "default": 10, "min": 5, "max": 20, "step": 1},
            {"key": "slow_period", "label": "慢线周期", "default": 30, "min": 20, "max": 60, "step": 1},
            {"key": "atr_period", "label": "ATR周期", "default": 14, "min": 7, "max": 21, "step": 1},
            {"key": "atr_mult", "label": "ATR倍数", "default": 3.0, "min": 1.0, "max": 6.0, "step": 0.5},
        ],
        "opt_params": [
            {"name": "fast_period", "label": "快线周期", "type": "int", "min": 5, "max": 20, "default": 10},
            {"name": "slow_period", "label": "慢线周期", "type": "int", "min": 20, "max": 60, "default": 30},
            {"name": "atr_period", "label": "ATR 周期", "type": "int", "min": 7, "max": 21, "default": 14},
            {"name": "atr_mult", "label": "ATR 倍数", "type": "float", "min": 1.0, "max": 6.0, "default": 3.0, "step": 0.5},
        ],
    },
]
