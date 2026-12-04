"""能力演示：按场景展示 funcpatch 的主要用法，可直接运行自检。

    python -m examples.modes.walkthrough

补丁函数必须定义在模块顶层（@patch 需要能取到完整源码），本文件即补丁模块。
每个场景把自己的补丁函数挂到一个临时命名空间，收集清单、应用、断言、回滚。
覆盖：完整替换、复用原实现、异步替换、基线校验失败回滚、部署前校验。
"""

from __future__ import annotations

import asyncio
import types

from funcpatch import Registry, manifest_from_functions, patch, validate_manifest

TARGET = "examples.modes.demo_module"


# --- 各场景的补丁函数（必须定义在模块顶层，便于 inspect 取源码） ---


@patch(f"{TARGET}:greet", owner="demo")
def replace_greet(name: str) -> str:
    """完整替换。"""
    return f"custom {name}"


@patch(f"{TARGET}:greet", owner="demo")
def reuse_greet(name: str) -> str:
    """复用原实现并增强。"""
    return globals()["__funcpatch_original__"](name).upper()


@patch(f"{TARGET}:async_greet", owner="demo")
async def replace_async(name: str) -> str:
    """替换异步函数。"""
    return f"patched async {name}"


@patch(f"{TARGET}:greet", owner="demo")
def tx_greet(name: str) -> str:
    """事务场景的补丁。"""
    return f"tx {name}"


@patch(f"{TARGET}:greet", owner="demo")
def validate_greet(name: str) -> str:
    """校验场景的补丁。"""
    return f"v {name}"


def _run(*names: str) -> Registry:
    """把指定补丁函数放进临时命名空间，收集清单并应用。"""
    module = types.ModuleType("walkthrough_scene")
    for name in names:
        setattr(module, name, globals()[name])
    manifest = manifest_from_functions(module, owner="demo")
    registry = Registry(manifest)
    assert registry.apply(), registry.validate()
    return registry


def _section(title: str) -> None:
    print(f"\n== {title} ==")


def scenario_replace() -> None:
    _section("replace：完整替换")
    from . import demo_module

    before = demo_module.greet("a")
    registry = _run("replace_greet")
    try:
        print("before:", before, "-> after:", demo_module.greet("a"))
        assert demo_module.greet("a") == "custom a"
    finally:
        registry.revert_all()


def scenario_reuse_original() -> None:
    _section("reuse original：复用原实现")
    from . import demo_module

    registry = _run("reuse_greet")
    try:
        print("greet ->", demo_module.greet("a"))
        assert demo_module.greet("a") == "HELLO A"
    finally:
        registry.revert_all()


def scenario_async() -> None:
    _section("async：替换异步函数")
    from . import demo_module

    registry = _run("replace_async")
    try:
        result = asyncio.run(demo_module.async_greet("a"))
        print("async_greet ->", result)
        assert result == "patched async a"
    finally:
        registry.revert_all()


def scenario_transaction() -> None:
    _section("transaction：基线 hash 不匹配时拒绝应用")
    from . import demo_module

    module = types.ModuleType("tx_scene")
    module.tx_greet = tx_greet
    manifest = manifest_from_functions(module, owner="demo")
    registry = Registry(manifest)
    # 故意写错基线 hash，apply 必须拒绝且不留半成品。
    object.__setattr__(manifest.units[0], "expect_base_hash", "0000000000000000")
    ok = registry.apply()
    print("apply with wrong hash ->", ok)
    assert ok is False
    assert not registry._applied
    assert demo_module.greet("a") == "hello a"


def scenario_validate() -> None:
    _section("validate：部署前只读校验")
    module = types.ModuleType("validate_scene")
    module.validate_greet = validate_greet
    manifest = manifest_from_functions(module, owner="demo")
    result = validate_manifest(manifest)
    print("valid:", result.ok)
    assert result.ok is True


def main() -> None:
    scenario_replace()
    scenario_reuse_original()
    scenario_async()
    scenario_transaction()
    scenario_validate()
    print("\n全部场景自检通过。")


if __name__ == "__main__":
    main()
