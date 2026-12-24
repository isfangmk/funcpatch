"""acme 的独立补丁清单。"""

from __future__ import annotations

from funcpatch import manifest_from_functions, patch


@patch("examples.distributed.shop:price", owner="acme")
def price(quantity: int) -> int:
    return quantity * 80


@patch("examples.distributed.shop:banner", owner="acme")
def banner() -> str:
    return "acme-membership"


manifest = manifest_from_functions()
