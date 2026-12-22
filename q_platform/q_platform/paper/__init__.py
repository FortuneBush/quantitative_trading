"""模拟盘：冻结信号、用真实行情逐日记账。只做研究记录，不连接券商、不下单。"""

from q_platform.paper.account import create, orders, status, update

__all__ = ["create", "orders", "status", "update"]
