"""被独立补丁包定制的商店模块。"""

from __future__ import annotations


def price(quantity: int) -> int:
    """按件计价。"""
    return quantity * 100


def banner() -> str:
    """返回默认品牌文案。"""
    return "standard"
