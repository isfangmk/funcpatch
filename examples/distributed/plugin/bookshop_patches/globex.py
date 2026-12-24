"""globex 的独立补丁清单。"""

from __future__ import annotations

from funcpatch import manifest_from_functions, patch


@patch("examples.distributed.shop:price", owner="globex")
def price(quantity: int) -> int:
    return quantity * 120


@patch("examples.distributed.shop:banner", owner="globex")
def banner() -> str:
    return "globex-partner"


manifest = manifest_from_functions()
