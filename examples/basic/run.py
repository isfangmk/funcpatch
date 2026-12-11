"""最小示例：应用补丁 → 看到效果 → 回滚。

python -m examples.basic.run
"""

from __future__ import annotations

from funcpatch import Registry

from . import demo_module
from .patch import manifest


def main() -> None:
    before = demo_module.build_headers("alice")
    print("补丁前:", before)

    registry = Registry(manifest, selected_owner="client_a", strict=True)
    assert registry.apply()
    after = demo_module.build_headers("alice")
    print("补丁后:", after)
    assert after == {"X-Source": "client_a", "X-Tenant": "alpha", "X-User": "ALICE"}

    assert registry.revert_all() == 1
    print("回滚后:", demo_module.build_headers("alice"))
    assert demo_module.build_headers("alice") == before

    print("最小示例通过。")


if __name__ == "__main__":
    main()
