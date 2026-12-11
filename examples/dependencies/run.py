"""引用归属示例：打印清单里的引用，再应用与回滚。

python -m examples.dependencies.run
"""

from __future__ import annotations

from funcpatch import Registry

from . import demo_module
from .patch import manifest

TARGET = "examples.dependencies.demo_module:compute"


def main() -> None:
    unit = manifest.unit_for(TARGET)
    assert unit is not None
    print("引用：")
    for ref in unit.references:
        print(f"  {ref.name or '<属性>'} -> {ref.target} [{ref.mode}]")

    before = demo_module.compute(3)
    print("补丁前:", before)
    assert before == 7  # 3 * 2 + 1

    registry = Registry(manifest, selected_owner="client", strict=True)
    assert registry.apply()
    print("补丁后:", demo_module.compute(3))
    # scale 从目标模块取（3 * 2），boost 随单元部署（+100）
    assert demo_module.compute(3) == 106
    assert not hasattr(demo_module, "boost")

    registry.revert_all()
    print("回滚后:", demo_module.compute(3))
    assert demo_module.compute(3) == before

    print("引用归属示例通过。")


if __name__ == "__main__":
    main()
