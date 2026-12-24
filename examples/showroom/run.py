"""演示声明式补丁的应用、冲突拦截、回滚与 owner 切换。"""

from __future__ import annotations

import asyncio

from examples.showroom import acme, bookstore, globex
from funcpatch import ConflictError, Registry, claims_snapshot


def snapshot() -> dict[str, object]:
    basket = bookstore.Basket.default()
    basket.label = "vip"
    return {
        "shipping": bookstore.shipping_fee(5),
        "total": bookstore.order_total(2, 10, 5),
        "quote": asyncio.run(bookstore.quote(3, 10)),
        "basket": basket.describe(),
    }


def main() -> None:
    baseline = snapshot()
    print("基线        :", baseline)

    first = Registry(acme.manifest, selected_owner="acme", strict=True)
    second = Registry(globex.manifest, selected_owner="globex", strict=True)

    assert first.apply()
    print("acme 生效   :", snapshot())
    print("占用快照    :", claims_snapshot())

    try:
        second.apply()
    except ConflictError as exc:
        print("冲突拦截    :", exc)

    assert first.revert_all() == len(acme.manifest.units)
    assert snapshot() == baseline

    assert second.apply()
    print("globex 生效 :", snapshot())
    assert second.revert_all() == len(globex.manifest.units)
    assert snapshot() == baseline
    print("回滚后      :", snapshot())


if __name__ == "__main__":
    main()
