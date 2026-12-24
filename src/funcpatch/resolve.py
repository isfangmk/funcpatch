"""目标符号解析：`module:attr` 形式的静态/运行期定位。"""

from __future__ import annotations

import importlib
import inspect
from dataclasses import dataclass
from typing import Any

from .exceptions import TargetNotFoundError
from .manifest import Reference
from .sources import definitions

_MISSING = object()


@dataclass(frozen=True)
class ResolvedTarget:
    module: object
    container: object
    attr: str
    raw: object


def split_target(target: str) -> tuple[str, str]:
    if not isinstance(target, str) or ":" not in target:
        raise ValueError("target 必须是 module:attr 形式")
    module_name, path = target.split(":", 1)
    module_parts = module_name.split(".")
    path_parts = path.split(".")
    if not all(part.isidentifier() for part in module_parts) or not all(
        part.isidentifier() for part in path_parts
    ):
        raise ValueError("target 必须是 module:attr 形式")
    return module_name, path


def _static_or_submodule(current: object, part: str) -> object:
    value = inspect.getattr_static(current, part, _MISSING)
    if value is not _MISSING:
        return value
    if inspect.ismodule(current):
        try:
            return importlib.import_module(f"{current.__name__}.{part}")
        except Exception:
            return _MISSING
    return _MISSING


def _resolve_attr_path(module: object, attr_path: str) -> tuple[object, str, object] | None:
    """按属性路径解析符号；属性缺失时尝试导入同名子模块。"""
    current: object = module
    parts = attr_path.split(".")
    for part in parts[:-1]:
        current = _static_or_submodule(current, part)
        if current is _MISSING:
            return None
    attr = parts[-1]
    raw = _static_or_submodule(current, attr)
    if raw is _MISSING:
        return None
    return current, attr, raw


def resolve_target(target: str) -> ResolvedTarget:
    module_name, path = split_target(target)
    try:
        module = importlib.import_module(module_name)
    except Exception as exc:
        raise TargetNotFoundError(f"目标模块无法导入：{module_name}（{exc}）") from exc
    resolved = _resolve_attr_path(module, path)
    if resolved is None:
        raise TargetNotFoundError(f"目标不存在：{target}")
    container, attr, raw = resolved
    return ResolvedTarget(module=module, container=container, attr=attr, raw=raw)


def classify_raw(raw: object) -> str:
    if isinstance(raw, classmethod):
        return "classmethod"
    if isinstance(raw, staticmethod):
        return "staticmethod"
    if isinstance(raw, property):
        return "property_get"
    if inspect.isclass(raw):
        return "class"
    if inspect.ismodule(raw):
        return "module"
    if inspect.isfunction(raw) or inspect.ismethod(raw) or inspect.isbuiltin(raw) or callable(raw):
        return "function"
    return "value"


def implementation_object(raw: object, kind: str) -> object:
    if isinstance(raw, property):
        if kind == "property_get":
            return raw.fget
        if kind == "property_set":
            return raw.fset
        if kind == "property_delete":
            return raw.fdel
        return raw.fget
    if isinstance(raw, (classmethod, staticmethod)):
        return raw.__func__
    return raw


def source_of_object(obj: Any) -> str | None:
    if obj is None:
        return None
    try:
        return inspect.getsource(obj)
    except (OSError, TypeError):
        return None


def source_for_target(target: str, kind: str) -> str | None:
    resolved = resolve_target(target)
    implementation = implementation_object(resolved.raw, kind)
    return source_of_object(implementation)


def detect_target_kind(target: str) -> str:
    resolved = resolve_target(target)
    raw = resolved.raw
    if isinstance(raw, property):
        return "property_get"
    return classify_raw(raw)


def _value_source(module_name: str, path: str) -> str | None:
    """值定义无法用 inspect 取源码，改从模块源码里按 LibCST 定义表读取。"""
    try:
        module = importlib.import_module(module_name)
    except Exception:
        return None
    source = source_of_object(module)
    if source is None:
        return None
    definition = definitions(source).get((path, "value"))
    return definition.code if definition is not None else None


def resolve_reference(ref: Reference, *, need_source: bool) -> tuple[object, str | None]:
    """解析引用目标，返回绑定对象与（可选）目标环境源码。"""
    module_name, _, attr_path = ref.target.partition(":")
    if not ref.target:
        raise TargetNotFoundError("引用目标为空")
    try:
        module = importlib.import_module(module_name)
    except Exception as exc:
        raise TargetNotFoundError(f"引用模块无法导入：{module_name}（{exc}）") from exc
    if not attr_path:
        return module, None
    resolved = _resolve_attr_path(module, attr_path)
    if resolved is None:
        try:
            current: object = getattr(module, attr_path)
        except Exception as exc:
            raise TargetNotFoundError(f"引用目标不存在：{ref.target}") from exc
    else:
        _container, _attr, current = resolved
    if ref.kind == "value":
        source = _value_source(module_name, attr_path) if need_source else None
        return current, source
    implementation = implementation_object(current, ref.kind)
    source = source_of_object(implementation) if need_source else None
    return implementation, source
