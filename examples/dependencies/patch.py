"""替代实现引用的符号分两类：

- scale：从目标模块导入，未改动 → 按引用校验（verify），运行时绑定目标模块的实现
- boost：插件里新增的助手 → 源码随单元一起部署，目标模块不需要知道它
"""

from __future__ import annotations

from funcpatch import manifest_from_functions, patch

from .demo_module import scale

TARGET = "examples.dependencies.demo_module"


def boost(x: int) -> int:
    return x + 100


@patch(f"{TARGET}:compute", owner="client")
def compute(x: int) -> int:
    return boost(scale(x))


manifest = manifest_from_functions()
