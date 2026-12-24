"""globex 租户的声明式补丁清单。"""

from __future__ import annotations

from typing import Any

from funcpatch import manifest_from_functions, patch


@patch("examples.showroom.bookstore:shipping_fee", owner="globex")
def shipping_fee(weight: float) -> float:
    """globex 的运费方案：统一包邮价。"""
    return 9.99 if weight > 0 else 0.0


@patch("examples.showroom.bookstore:order_total", owner="globex")
def order_total(quantity: int, unit_price: float, weight: float) -> float:
    subtotal = round(quantity * unit_price * 1.08, 2)
    return round(subtotal + shipping_fee(weight), 2)


@patch("examples.showroom.bookstore:Basket.default", owner="globex", kind="classmethod")
def default(cls: Any) -> Any:
    return cls("globex-default")


@patch("examples.showroom.bookstore:Basket.label", owner="globex", kind="property_set")
def label(self: Any, value: str) -> None:
    self._label = value.upper()


manifest = manifest_from_functions()
