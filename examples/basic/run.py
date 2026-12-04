"""最小示例的运行入口。

    python -m examples.basic.run

演示"应用补丁 → 看到效果 → 回滚恢复"的完整流程。
"""

from __future__ import annotations

from funcpatch import Registry, manifest_from_functions

from . import patch as patch_module


def main() -> None:
    from . import demo_module

    print("补丁前:", demo_module.build_headers("alice"))

    manifest = manifest_from_functions(patch_module, owner="client_a")
    registry = Registry(manifest)
    if not registry.apply():
        print("补丁未生效，拒绝原因:", registry.validate())
        return
    print("补丁后:", demo_module.build_headers("alice"))

    registry.revert_all()
    print("回滚后:", demo_module.build_headers("alice"))


if __name__ == "__main__":
    main()
