"""目标解析：把 "module:attr.path" 落到具体对象，并取出可校验的部分。"""

from __future__ import annotations

import importlib
import inspect
from dataclasses import dataclass
from typing import Any

from .exceptions import TargetNotFoundError
from .sources import (
    CLASS,
    CLASSMETHOD,
    FUNCTION,
    PROPERTY_DELETE,
    PROPERTY_GET,
    PROPERTY_SET,
    STATICMETHOD,
    VALUE,
)

MODULE = "module"


def parse_target(target: str) -> tuple[str, tuple[str, ...]]:
    """拆分 "module:attr.path"；格式不对时抛 TargetNotFoundError。"""
    module, sep, path = target.partition(":")
    parts = tuple(p for p in path.split(".") if p)
    if not module or (sep and not parts):
        raise TargetNotFoundError(f"目标必须是 'module:attr' 形式，收到 {target!r}")
    return module, parts


def kind_of(value: Any) -> str:
    """运行时对象 -> 清单里的种类名。"""
    if isinstance(value, classmethod):
        return CLASSMETHOD
    if isinstance(value, staticmethod):
        return STATICMETHOD
    if isinstance(value, property):
        return PROPERTY_GET
    if inspect.ismodule(value):
        return MODULE
    if inspect.isclass(value):
        return CLASS
    if callable(value):
        return FUNCTION
    return VALUE


@dataclass(frozen=True)
class ResolvedTarget:
    """目标在运行时的落点。"""

    target: str
    owner: Any  # 父对象上的当前值（可能是描述符或模块本身）
    function: Any  # 可校验的底层对象；模块与常量没有可校验的实现
    parent: Any = None
    attr: str = ""

    def install(self, value: Any) -> None:
        setattr(self.parent, self.attr, value)

    def restore(self) -> None:
        setattr(self.parent, self.attr, self.owner)


def _underlying(value: Any, kind: str) -> Any:
    if isinstance(value, (classmethod, staticmethod)):
        return value.__func__
    if isinstance(value, property):
        return {
            PROPERTY_GET: value.fget,
            PROPERTY_SET: value.fset,
            PROPERTY_DELETE: value.fdel,
        }.get(kind, value.fget)
    return value


def _raw_attribute(parent: Any, attr: str) -> Any:
    """取父对象上的原始属性。

    类属性从类的 __dict__ 取：getattr 会触发描述符协议，classmethod 返回绑定
    方法、staticmethod 返回裸函数，拿不到原始描述符，也就无法判定种类。
    """
    if inspect.isclass(parent):
        for klass in inspect.getmro(parent):
            if attr in vars(klass):
                return vars(klass)[attr]
    return getattr(parent, attr)


def resolve(target: str, kind: str, *, callable_required: bool = True) -> ResolvedTarget:
    """导入目标模块并解析属性路径；不执行目标代码。

    kind 为 "module" 时 target 就是模块名。callable_required 为 False 时允许
    解析常量、类等不可调用对象（外部依赖只需要读取与校验）。
    """
    module_name, parts = parse_target(target)
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        raise TargetNotFoundError(f"目标模块 {module_name} 无法导入：{exc}") from exc
    if kind == MODULE:
        return ResolvedTarget(target, module, None)
    parent: Any = module
    for segment in parts[:-1]:
        try:
            parent = getattr(parent, segment)
        except AttributeError as exc:
            raise TargetNotFoundError(f"目标 {target} 的路径 {segment!r} 不存在") from exc
    attr = parts[-1]
    if not hasattr(parent, attr):
        raise TargetNotFoundError(f"目标 {target} 不存在")
    owner = _raw_attribute(parent, attr)
    function = _underlying(owner, kind)
    if callable_required and (function is None or not callable(function)):
        raise TargetNotFoundError(f"目标 {target} 没有 {kind} 对应的可调用实现")
    return ResolvedTarget(target, owner, function, parent, attr)
