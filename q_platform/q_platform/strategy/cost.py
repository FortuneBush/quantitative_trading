"""A 股交易成本（个人账户）。

* 佣金：成交额 × 费率，单笔不足最低佣金按最低佣金收（买卖双向）。小资金分散买很多只时，最低 5 元是主要成本；
* 印花税：只在卖出时收，2023-08-28 起由千分之一减半为万分之五；
* 过户费：成交额的十万分之一（沪深两市 2022-04-29 起统一，之前只收沪市；这里统一按现行标准）；
* 滑点：按成交额的比例扣，默认 0（小资金、开盘价成交，按用户设定可忽略），压力测试时调大。
"""

from __future__ import annotations

from dataclasses import dataclass

STAMP_DUTY_CUT = "2023-08-28"       # 印花税减半生效日


@dataclass(frozen=True)
class CostModel:
    commission_rate: float = 0.00025      # 万 2.5
    min_commission: float = 5.0           # 元
    transfer_rate: float = 0.00001        # 过户费
    stamp_duty_old: float = 0.001         # 2023-08-28 之前
    stamp_duty_new: float = 0.0005
    slippage_rate: float = 0.0

    def commission(self, amount: float) -> float:
        return 0.0 if amount <= 0 else max(amount * self.commission_rate, self.min_commission)

    def buy_cost(self, amount: float) -> float:
        if amount <= 0:
            return 0.0
        return self.commission(amount) + amount * (self.transfer_rate + self.slippage_rate)

    def sell_cost(self, amount: float, day: str) -> float:
        if amount <= 0:
            return 0.0
        duty = self.stamp_duty_new if day >= STAMP_DUTY_CUT else self.stamp_duty_old
        return self.commission(amount) + amount * (duty + self.transfer_rate + self.slippage_rate)

    def describe(self) -> str:
        text = "佣金万{:g}（单笔最低 {:g} 元）+ 卖出印花税（2023-08-28 前 {:g}‰，之后 {:g}‰）+ 过户费十万分之{:g}".format(
            self.commission_rate * 1e4, self.min_commission, self.stamp_duty_old * 1e3, self.stamp_duty_new * 1e3,
            self.transfer_rate * 1e5)
        if self.slippage_rate:
            text += " + 滑点 {:g}‰".format(self.slippage_rate * 1e3)
        return text


ZERO_COST = CostModel(commission_rate=0.0, min_commission=0.0, transfer_rate=0.0, stamp_duty_old=0.0,
                      stamp_duty_new=0.0, slippage_rate=0.0)
