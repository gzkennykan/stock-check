"""
回测引擎封装
"""
import backtrader as bt
import pandas as pd
from datetime import datetime

from config import INITIAL_CASH, RISK_FREE_RATE
from analysis.metrics import compute_sharpe
from .broker import set_a_share_broker


class CerebroBuilder:
    """封装 cerebro 的创建和配置"""

    def __init__(self, initial_cash: float = INITIAL_CASH, slippage=None, transfer_fee=None):
        self.cerebro = bt.Cerebro()
        self.cerebro.broker.setcash(initial_cash)
        set_a_share_broker(self.cerebro, slippage=slippage, transfer_fee=transfer_fee)

    def add_data(self, df: pd.DataFrame, name: str = "data") -> None:
        """添加行情数据"""
        data = bt.feeds.PandasData(dataname=df, name=name)
        self.cerebro.adddata(data)

    def add_strategy(self, strategy_cls, **params) -> None:
        self.cerebro.addstrategy(strategy_cls, **params)

    def add_analyzers(self) -> None:
        # 夏普比率不再用 bt.analyzers.SharpeRatio（口径与本库不统一）；
        # 改由公共函数 compute_sharpe 从 TimeReturn 日收益序列统一计算。
        self.cerebro.addanalyzer(bt.analyzers.DrawDown, _name="drawdown")
        self.cerebro.addanalyzer(bt.analyzers.TradeAnalyzer, _name="trades")
        self.cerebro.addanalyzer(bt.analyzers.TimeReturn, _name="returns",
                                 timeframe=bt.TimeFrame.Days)

    def build(self) -> bt.Cerebro:
        self.add_analyzers()
        return self.cerebro


def _strategy_returns(strat) -> list[float]:
    """从策略的 TimeReturn 分析器提取纯净日收益序列（list[float]）。

    ``TimeReturn.get_analysis()`` 返回 ``AutoOrderedDict``（``OrderedDict`` 子类），
    其 ``values()`` 即逐日收益；取不到时返回空列表，绝不抛异常。
    """
    rets = _safe_analyzer(strat, "returns") or {}
    try:
        return [float(v) for v in rets.values()]
    except Exception:
        return []


def _strategy_sharpe(strat) -> float | None:
    """用公共入口计算策略夏普（单一口径，替代已停用的 backtrader 分析器）。"""
    return compute_sharpe(_strategy_returns(strat), rf=RISK_FREE_RATE, ddof=1)


def run_backtest(strategy_cls, df: pd.DataFrame, strategy_params: dict | None = None,
                 symbol: str = "", name: str = "",
                 slippage: float | None = None, transfer_fee: float | None = None) -> dict:
    """
    运行单次回测，返回结果字典。

    参数:
        strategy_cls: 策略类
        df: 行情数据 DataFrame (需包含 open/high/low/close/volume)
        strategy_params: 策略参数字典
        symbol: 股票代码（用于涨跌停幅度判断）
        name: 股票名称（用于涨跌停分档：识别 ST/*ST 切换幅度）
        slippage: 滑点比例；None -> config.SLIPPAGE（现实档 0.001）
        transfer_fee: 过户费率；None -> config.TRANSFER_FEE（双向 0.00001）
    返回:
        包含策略实例、分析器结果、最终资金的字典
    """
    builder = CerebroBuilder(slippage=slippage, transfer_fee=transfer_fee)
    builder.add_data(df)
    kwargs = dict(strategy_params or {})
    kwargs.setdefault("symbol", symbol)
    kwargs.setdefault("name", name)
    builder.add_strategy(strategy_cls, **kwargs)
    cerebro = builder.build()

    start_val = cerebro.broker.getvalue()
    results = cerebro.run()
    end_val = cerebro.broker.getvalue()

    if not results:
        return {"error": "回测未产生结果"}

    strat = results[0]
    return {
        "strategy": strat,
        "start_value": start_val,
        "end_value": end_val,
        "total_return": (end_val / start_val) - 1,
        "sharpe": _strategy_sharpe(strat),
        "drawdown": _safe_analyzer(strat, "drawdown"),
        "trades": _safe_analyzer(strat, "trades"),
        "returns": _safe_analyzer(strat, "returns"),
    }


def run_multi_backtest(strategy_map: dict, df: pd.DataFrame,
                       symbol: str = "", name: str = "",
                       slippage: float | None = None, transfer_fee: float | None = None) -> dict[str, dict]:
    """
    运行多策略回测对比。

    参数:
        strategy_map: {"策略名": (策略类, 参数字典)}  e.g. {"MACross": (MACrossStrategy, {"fast": 5} ...)}
        df: 行情数据
        symbol: 股票代码（涨跌停幅度判断）
        name: 股票名称（原样透传给各策略，勿被循环变量覆盖）
        slippage: 滑点比例；None -> config.SLIPPAGE
        transfer_fee: 过户费率；None -> config.TRANSFER_FEE
    返回:
        {"策略名": 结果字典, ...}
    """
    results = {}
    for strat_name, (cls, params) in strategy_map.items():
        print(f"\n{'='*50}\n运行策略: {strat_name}\n{'='*50}")
        results[strat_name] = run_backtest(
            cls, df, params, symbol=symbol, name=name,
            slippage=slippage, transfer_fee=transfer_fee,
        )
    return results


def _safe_analyzer(strat, name: str, key: str | None = None):
    """安全获取分析器结果"""
    try:
        ana = strat.analyzers.getbyname(name)
        if ana is None:
            return None
        result = ana.get_analysis()
        if key and isinstance(result, dict):
            return result.get(key)
        return result
    except Exception:
        return None
