"""被定制的书店核心模块，不包含任何补丁相关代码。"""

from __future__ import annotations

BASE_SHIPPING = 4.0


def shipping_fee(weight: float) -> float:
    """按包裹重量计算运费。"""
    if weight <= 2:
        return BASE_SHIPPING
    return round(BASE_SHIPPING + (weight - 2) * 1.5, 2)


def order_total(quantity: int, unit_price: float, weight: float) -> float:
    """计算订单总额（含运费）。"""
    return round(quantity * unit_price + shipping_fee(weight), 2)


class Basket:
    """带属性与类级别成员方法的购物篮。"""

    def __init__(self, label: str = "retail") -> None:
        self._label = label

    @property
    def label(self) -> str:
        return self._label

    @label.setter
    def label(self, value: str) -> None:
        self._label = value

    @label.deleter
    def label(self) -> None:
        self._label = "cleared"

    @classmethod
    def default(cls) -> Basket:
        return cls("retail")

    @staticmethod
    def currency() -> str:
        return "USD"

    def describe(self) -> str:
        return f"{self.label}:{self.currency()}"


async def quote(quantity: int, unit_price: float) -> float:
    """异步报价。"""
    return round(quantity * unit_price, 2)
