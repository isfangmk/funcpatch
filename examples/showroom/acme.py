"""acme 租户的声明式补丁清单。"""

from __future__ import annotations

from funcpatch import manifest_from_functions, patch


def loyalty_discount(amount: float) -> float:
    """本地助手：随使用它的替换单元一起部署。"""
    return round(amount * 0.9, 2)


@patch("examples.showroom.bookstore:shipping_fee", owner="acme")
def shipping_fee(weight: float) -> float:
    """acme 的运费方案：首重固定，续重更便宜。"""
    return round(6.0 + max(weight - 2.0, 0.0) * 1.2, 2)


@patch("examples.showroom.bookstore:order_total", owner="acme")
def order_total(quantity: int, unit_price: float, weight: float) -> float:
    """引用本清单里的 shipping_fee（replace）并使用本地助手。"""
    subtotal = loyalty_discount(round(quantity * unit_price, 2))
    return round(subtotal + shipping_fee(weight), 2)


@patch("examples.showroom.bookstore:quote", owner="acme")
async def quote(quantity: int, unit_price: float) -> float:
    return round(quantity * unit_price * 0.95, 2)


@patch("examples.showroom.bookstore:Basket.currency", owner="acme", kind="staticmethod")
def currency() -> str:
    return "EUR"


@patch("examples.showroom.bookstore:Basket.label", owner="acme", kind="property_get")
def label(self) -> str:
    return f"acme:{self._label}"


manifest = manifest_from_functions()
