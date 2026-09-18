"""
A 股交易成本模型：佣金、印花税、过户费

成本契约（来自 config.py，已冻结）:
  COMMISSION_RATE = 0.0003  佣金万三（最低 5 元）
  STAMP_TAX       = 0.0005  印花税卖出单边万五 = 0.05%
  TRANSFER_FEE    = 0.00001 过户费 双向 0.01‰
  SLIPPAGE        = 0.001   滑点（1 跳）
"""
import backtrader as bt
from config import COMMISSION_RATE, STAMP_TAX, SLIPPAGE, TRANSFER_FEE


class AShareCommission(bt.CommInfoBase):
    params = (
        ("commission", COMMISSION_RATE),  # 佣金万三
        ("stamp_duty", STAMP_TAX),        # 印花税万五 = 0.05%，2023-08-28 起，仅卖出
        ("stamp_duty_side", "sell"),      # 只在卖出时收印花税
        ("transfer_fee", TRANSFER_FEE),   # 过户费 双向 0.01‰（2022-04-29 起）
        # percabs=True: 让 commission 以绝对小数（0.0003 = 0.03% 万三）参与计算，
        # 否则 Backtrader 默认会再除以 100（0.0003% 万分之零点零三），导致佣金被系统性低估。
        ("percabs", True),
    )

    def _getcommission(self, size, price, pseudoexec):
        value = abs(size) * price
        # 佣金：按成交额计，最低 5 元（下限独立于过户费，过户费不被 5 元吞掉）
        comm = max(value * self.params.commission, 5.0)
        # 印花税：卖出单边
        if self.params.stamp_duty_side == "sell" and size < 0:
            comm += value * self.params.stamp_duty
        elif self.params.stamp_duty_side == "buy" and size > 0:
            comm += value * self.params.stamp_duty
        # 过户费：买卖双向收取，与佣金分开计算后相加（不并入 max 下限）
        comm += value * self.params.transfer_fee
        return comm


def set_a_share_broker(cerebro: bt.Cerebro, slippage=None, transfer_fee=None) -> None:
    """为 cerebro 配置 A 股交易成本（佣金 / 印花税 / 过户费 + 滑点）。

    slippage:    滑点比例；None -> config.SLIPPAGE（保持向后兼容：老调用点不传即拿到现实档默认 0.001）
    transfer_fee: 过户费率；None -> config.TRANSFER_FEE（同上，默认双向 0.00001）

    滑点语义（Backtrader set_slippage_perc，乘数）：买入价 = price × (1 + slippage)，
    卖出价 = price × (1 - slippage)，即 0.001 相当于成交价向不利方向偏离 0.1%。
    """
    if slippage is None:
        slippage = SLIPPAGE
    if transfer_fee is None:
        transfer_fee = TRANSFER_FEE
    comm_info = AShareCommission(transfer_fee=transfer_fee)
    cerebro.broker.addcommissioninfo(comm_info)
    cerebro.broker.set_slippage_perc(slippage)
