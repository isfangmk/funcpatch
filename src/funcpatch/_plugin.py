"""手动插件开发：用装饰器声明补丁，不依赖 git commit。

典型用法：

    from funcpatch import patch, manifest_from_functions

    @patch("app.core:compute", owner="client_a")
    def my_compute(x):
        return x + 2

    manifest = manifest_from_functions()   # 收集所有 @patch 声明

装饰器把 SymbolUnit 挂在函数的元数据上，manifest_from_functions 扫描调用方
模块收集它们。替代实现必须是写在真实 .py 文件里的函数（inspect 能取源码）。
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any

from ._manifest import PatchManifest, SymbolUnit
from .exceptions import GenerationError

_DECLS_ATTR = "__funcpatch_declaration__"


def patch(
    target: str,
    *,
    owner: str = "",
    expect_hash: str = "",
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """把一个函数声明为目标的替代实现。

    target 为 ``"module:attr"`` 形式；expect_hash 为空时从目标模块当前实现读取。
    """
    module_name, sep, attr_path = target.partition(":")
    if not sep or not module_name or not attr_path:
        raise ValueError(f"target 必须是 'module:attr' 形式，收到 {target!r}")

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        unit = SymbolUnit.from_function(module_name, attr_path, func, expect_hash=expect_hash)
        setattr(func, _DECLS_ATTR, (target, owner, unit))
        return func

    return decorator


def _filter_by_owner(
    target: str,
    decl_owner: str,
    selected_owner: str,
) -> bool:
    """是否纳入当前 owner 的选择范围。"""
    if selected_owner and decl_owner and selected_owner != decl_owner:
        return False
    return True


def manifest_from_functions(
    module: Any = None,
    *,
    owner: str = "",
) -> PatchManifest:
    """收集模块中所有 @patch 声明，生成清单。

    module 为 None 时取调用方模块（通常在插件模块顶层调用）。
    owner 给定后作为筛选条件并直接写入清单；未给定时从声明推导：
    全部声明同一个 owner 时采用它，声明不一致时拒绝隐式混装。
    """
    if module is None:
        frame = inspect.currentframe()
        caller = frame.f_back if frame is not None else None
        module = inspect.getmodule(caller) if caller is not None else None
    if module is None:
        raise GenerationError("无法确定要扫描的模块，请显式传 module")

    units: list[SymbolUnit] = []
    targets: dict[str, str] = {}
    declaration_owners: set[str] = set()
    for _name, value in vars(module).items():
        decl = getattr(value, _DECLS_ATTR, None)
        if decl is None:
            continue
        target, decl_owner, unit = decl
        if target in targets:
            raise ValueError(
                f"目标 {target!r} 在本模块重复声明：{targets[target]!r} 与 {_name!r}；"
                "同一清单不能为同一目标提供多个实现"
            )
        targets[target] = _name
        if decl_owner:
            declaration_owners.add(decl_owner)
        if not _filter_by_owner(target, decl_owner, owner):
            continue
        units.append(unit)

    if owner:
        manifest_owner = owner
    elif len(declaration_owners) == 1:
        manifest_owner = next(iter(declaration_owners))
    elif len(declaration_owners) > 1:
        raise ValueError(
            f"模块中的 @patch 声明存在多个 owner：{sorted(declaration_owners)}；"
            "请显式传 owner 以明确清单归属"
        )
    else:
        manifest_owner = ""

    return PatchManifest(owner=manifest_owner, units=tuple(units))
