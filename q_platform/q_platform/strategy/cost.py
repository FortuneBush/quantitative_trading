"""A 股交易成本（个人账户）。

* 佣金：成交额 × 费率，单笔不足最低佣金按最低佣金收（买卖双向）。小资金分散买很多只时，最低 5 元是主要成本；
* 印花税：只在卖出时收，2023-08-28 起由千分之一减半为万分之五；
* 过户费：成交额的十万分之一（沪深两市 2022-04-29 起统一，之前只收沪市；这里统一按现行标准）；
* 滑点：每次买卖取「成交额的 0.1%」和「一个最小价位（0.01 元）」里较大的。低价股一分钱就占不小的比例
  （3.5 元的股票约 0.29%），只按固定比例算会低估。来不及拿到开盘价、挂单差一档都算在这里面。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional

STAMP_DUTY_CUT = "2023-08-28"       # 印花税减半生效日
TICK = 0.01                         # A 股最小价位（元）


@dataclass(frozen=True)
class CostModel:
    commission_rate: float = 0.00025      # 万 2.5
    min_commission: float = 5.0           # 元
    transfer_rate: float = 0.00001        # 过户费
    stamp_duty_old: float = 0.001         # 2023-08-28 之前
    stamp_duty_new: float = 0.0005
    slippage_rate: float = 0.001          # 单边，成交额比例
    slippage_ticks: float = 1.0           # 单边，至少差几个最小价位

    def slippage(self, price: Optional[float] = None) -> float:
        """单边滑点占成交额的比例。price 是不复权成交价；没有价格（退市了结）时只按固定比例。"""

        if price is None or not math.isfinite(price) or price <= 0:
            return self.slippage_rate
        return max(self.slippage_rate, self.slippage_ticks * TICK / price)

    def commission(self, amount: float) -> float:
        return 0.0 if amount <= 0 else max(amount * self.commission_rate, self.min_commission)

    def buy_cost(self, amount: float, price: Optional[float] = None) -> float:
        if amount <= 0:
            return 0.0
        return self.commission(amount) + amount * (self.transfer_rate + self.slippage(price))

    def sell_cost(self, amount: float, day: str, price: Optional[float] = None) -> float:
        if amount <= 0:
            return 0.0
        duty = self.stamp_duty_new if day >= STAMP_DUTY_CUT else self.stamp_duty_old
        return self.commission(amount) + amount * (duty + self.transfer_rate + self.slippage(price))

    def describe(self) -> str:
        text = "佣金万{:g}（单笔最低 {:g} 元）+ 卖出印花税（2023-08-28 前 {:g}‰，之后 {:g}‰）+ 过户费十万分之{:g}".format(
            self.commission_rate * 1e4, self.min_commission, self.stamp_duty_old * 1e3, self.stamp_duty_new * 1e3,
            self.transfer_rate * 1e5)
        if self.slippage_rate or self.slippage_ticks:
            text += " + 单边滑点（{:g}‰ 与 {:g} 分钱取较大）".format(self.slippage_rate * 1e3, self.slippage_ticks * TICK * 100)
        return text


ZERO_COST = CostModel(commission_rate=0.0, min_commission=0.0, transfer_rate=0.0, stamp_duty_old=0.0,
                      stamp_duty_new=0.0, slippage_rate=0.0, slippage_ticks=0.0)
