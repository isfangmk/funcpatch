"""运行期补丁注册表：两阶段应用、单一生效与可回滚。"""

from __future__ import annotations

import ast
import inspect
import logging
import sys
import threading
import types
import weakref
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .exceptions import ConflictError, PatchRejectedError, TargetNotFoundError
from .fingerprint import fingerprint
from .manifest import PatchManifest, PatchUnit, Reference
from .resolve import implementation_object, resolve_reference, resolve_target, source_of_object
from .validation import validate_manifest

logger = logging.getLogger("funcpatch.registry")

_CLAIM_LOCK = threading.RLock()
# 占用键 -> (owner, 持有注册表弱引用)
_CLAIMS: dict[str, tuple[str, weakref.ReferenceType[Any]]] = {}


def _claim_alive(entry: tuple[str, weakref.ReferenceType[Any]] | None) -> bool:
    return entry is not None and entry[1]() is not None


def claim_key(target: str, kind: str = "function") -> str:
    if kind in {"property_get", "property_set", "property_delete"}:
        return f"{target}#{kind}"
    return target


def claims_snapshot() -> dict[str, str]:
    with _CLAIM_LOCK:
        snapshot: dict[str, str] = {}
        for key, (owner, holder) in list(_CLAIMS.items()):
            if holder() is None:
                del _CLAIMS[key]
                continue
            snapshot[key] = owner
        return snapshot


def clear_claim(target: str, kind: str = "function") -> bool:
    key = claim_key(target, kind)
    with _CLAIM_LOCK:
        if key in _CLAIMS:
            del _CLAIMS[key]
            return True
        return False


@dataclass
class _Applied:
    unit: PatchUnit
    container: object
    attr: str
    original_raw: object
    namespace: dict[str, Any]
    actual_name: str
    replacement: Any
    binding_value: Any
    references: tuple[Reference, ...]
    undo_actions: list[Callable[[], None]] = field(default_factory=list)


@dataclass
class _Synthesized:
    unit: PatchUnit
    resolved: Any
    original_impl: Any
    original_raw: object
    namespace: dict[str, Any]
    actual_name: str
    replacement: Any
    binding_value: Any
    references: tuple[Reference, ...]


def _future_flags(module: object) -> int:
    """读取目标模块的 future 编译标志，保持注解求值语义与目标环境一致。"""
    import __future__

    source = source_of_object(module)
    if source is None:
        return 0
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return 0
    flags = 0
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom) and stmt.module == "__future__":
            for alias in stmt.names:
                feature = getattr(__future__, alias.name, None)
                if feature is not None:
                    flags |= feature.compiler_flag
    return flags


def _payload_definition_name(payload: str, fallback: str) -> str:
    try:
        tree = ast.parse(payload)
    except SyntaxError:
        return fallback
    names = [
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    ]
    return names[-1] if names else fallback


def _rebind_function_references(
    function: Any,
    original: Any,
    replacement: Any,
    actions: list[Callable[[], None]],
) -> None:
    """改绑函数默认参数与闭包中捕获的旧实现，并记录可回滚动作。"""
    defaults = getattr(function, "__defaults__", None)
    if defaults and any(value is original for value in defaults):
        old_defaults = defaults
        function.__defaults__ = tuple(
            replacement if value is original else value for value in old_defaults
        )
        actions.append(lambda func=function, old=old_defaults: setattr(func, "__defaults__", old))
    kwdefaults = getattr(function, "__kwdefaults__", None)
    if isinstance(kwdefaults, dict):
        for key, value in list(kwdefaults.items()):
            if value is original:
                kwdefaults[key] = replacement
                actions.append(
                    lambda mapping=kwdefaults, name=key, old=value: mapping.__setitem__(name, old)
                )
    for cell in getattr(function, "__closure__", None) or ():
        try:
            value = cell.cell_contents
        except ValueError:
            continue
        if value is original:
            cell.cell_contents = replacement
            actions.append(lambda target=cell, old=original: setattr(target, "cell_contents", old))


def _rebind_class_references(
    cls: type,
    original: Any,
    replacement: Any,
    actions: list[Callable[[], None]],
    seen_classes: set[int],
    seen_functions: set[int],
) -> None:
    """改绑类属性、描述符访问器与类内方法中捕获的旧实现。"""
    if id(cls) in seen_classes:
        return
    seen_classes.add(id(cls))
    for name, raw in list(cls.__dict__.items()):
        if raw is original:
            setattr(cls, name, replacement)
            actions.append(lambda owner=cls, attr=name, old=raw: setattr(owner, attr, old))
            continue
        if isinstance(raw, staticmethod) and raw.__func__ is original:
            setattr(cls, name, staticmethod(replacement))
            actions.append(lambda owner=cls, attr=name, old=raw: setattr(owner, attr, old))
            continue
        if isinstance(raw, classmethod) and raw.__func__ is original:
            setattr(cls, name, classmethod(replacement))
            actions.append(lambda owner=cls, attr=name, old=raw: setattr(owner, attr, old))
            continue
        if isinstance(raw, property):
            fget = replacement if raw.fget is original else raw.fget
            fset = replacement if raw.fset is original else raw.fset
            fdel = replacement if raw.fdel is original else raw.fdel
            if (fget, fset, fdel) != (raw.fget, raw.fset, raw.fdel):
                updated = property(fget, fset, fdel, raw.__doc__)
                setattr(cls, name, updated)
                actions.append(lambda owner=cls, attr=name, old=raw: setattr(owner, attr, old))
            for accessor in (raw.fget, raw.fset, raw.fdel):
                if inspect.isfunction(accessor) and id(accessor) not in seen_functions:
                    seen_functions.add(id(accessor))
                    _rebind_function_references(accessor, original, replacement, actions)
            continue
        if inspect.isclass(raw):
            _rebind_class_references(
                raw, original, replacement, actions, seen_classes, seen_functions
            )
            continue
        if inspect.isfunction(raw) or isinstance(raw, (staticmethod, classmethod)):
            function = raw.__func__ if isinstance(raw, (staticmethod, classmethod)) else raw
            if function is original or function is replacement:
                continue
            if id(function) not in seen_functions:
                seen_functions.add(id(function))
                _rebind_function_references(function, original, replacement, actions)


def _rebind_loaded_references(
    container: object,
    attr: str,
    original: Any,
    replacement: Any,
) -> list[Callable[[], None]]:
    """扫描已加载模块，改绑旧实现的直接别名与已捕获引用并返回回滚动作。"""
    actions: list[Callable[[], None]] = []
    seen_classes: set[int] = set()
    seen_functions: set[int] = set()

    for module in list(sys.modules.values()):
        if module is None:
            continue
        namespace = getattr(module, "__dict__", None)
        if not isinstance(namespace, dict):
            continue
        module_name = getattr(module, "__name__", "")
        for name, value in list(namespace.items()):
            if namespace is container.__dict__ and name == attr:
                continue
            if value is original:
                namespace[name] = replacement
                actions.append(
                    lambda target=namespace, key=name, old=value: target.__setitem__(key, old)
                )
        for value in list(namespace.values()):
            if value is original or value is replacement:
                continue
            if inspect.isfunction(value):
                if getattr(value, "__module__", None) != module_name:
                    continue
                if id(value) not in seen_functions:
                    seen_functions.add(id(value))
                    _rebind_function_references(value, original, replacement, actions)
            elif inspect.isclass(value):
                if getattr(value, "__module__", None) != module_name:
                    continue
                _rebind_class_references(
                    value, original, replacement, actions, seen_classes, seen_functions
                )
    return actions


class Registry:
    """一份清单的运行期状态。"""

    def __init__(
        self, manifest: PatchManifest, *, selected_owner: str = "", strict: bool = False
    ) -> None:
        self.manifest = manifest
        self.selected_owner = selected_owner
        self.strict = strict
        self._lock = threading.RLock()
        self._entries: list[_Applied] = []
        self._applied_keys: set[tuple[str, str]] = set()
        self._owned_claims: set[str] = set()

    @property
    def applied_targets(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(entry.unit.target for entry in self._entries)

    def is_applied(self, target: str, kind: str | None = None) -> bool:
        with self._lock:
            for entry in self._entries:
                if entry.unit.target == target and (kind is None or entry.unit.kind == kind):
                    return True
            return False

    def check(self) -> list[str]:
        return validate_manifest(self.manifest, owner=self.selected_owner).problems

    def apply(self, modules: set[str] | None = None) -> bool:
        with self._lock:
            try:
                problems = validate_manifest(self.manifest, owner=self.selected_owner).problems
                if problems:
                    raise PatchRejectedError(f"清单校验失败：{'；'.join(problems)}")
                module_filter = set(modules) if modules is not None else None
                pending: list[PatchUnit] = []
                for unit in self.manifest.units:
                    key = (unit.target, unit.kind)
                    if key in self._applied_keys:
                        continue
                    if module_filter is not None and unit.module not in module_filter:
                        continue
                    pending.append(unit)
                if not pending:
                    return True
                self._apply_batch(pending)
                return True
            except Exception as exc:
                # 应用失败已完整回滚，修复基线、依赖或占用状态后允许再次调用 apply。
                if isinstance(exc, (ConflictError, TargetNotFoundError, PatchRejectedError)):
                    failure: Exception = exc
                else:
                    failure = PatchRejectedError(f"应用失败：{exc}")
                logger.warning("补丁应用失败 owner=%s: %s", self.manifest.owner, failure)
                if self.strict:
                    raise failure from exc
                return False

    def _validate_and_synthesize(
        self, pending: list[PatchUnit]
    ) -> tuple[list[_Synthesized], list[tuple[dict[str, Any], str, Any]]]:
        prepared: list[tuple[PatchUnit, Any, Any, object]] = []
        for unit in pending:
            resolved = resolve_target(unit.target)
            raw = resolved.raw
            original_impl = implementation_object(raw, unit.kind)
            source = source_of_object(original_impl)
            if source is None:
                raise PatchRejectedError(f"基线源码不可读取：{unit.target}")
            if fingerprint(source) != unit.base_fingerprint:
                raise PatchRejectedError(f"基线漂移：{unit.target}")
            prepared.append((unit, resolved, original_impl, raw))

        # 引用校验：先全部验证，再合成
        reference_values: dict[tuple[str, str], dict[str, Any]] = {}
        for unit, _resolved, _original_impl, _raw in prepared:
            bindings: dict[str, Any] = {}
            for ref in unit.references:
                if ref.mode == "verify":
                    obj, source = resolve_reference(ref, need_source=bool(ref.base_fingerprint))
                    if ref.base_fingerprint:
                        if source is None:
                            raise PatchRejectedError(f"依赖源码不可读取：{ref.target}")
                        if fingerprint(source) != ref.base_fingerprint:
                            raise PatchRejectedError(f"依赖漂移 {ref.target}")
                    if ref.name:
                        bindings[ref.name] = obj
                elif ref.mode == "replace":
                    obj, _source = resolve_reference(ref, need_source=False)
                    if ref.name:
                        bindings[ref.name] = obj
                else:
                    raise PatchRejectedError(f"未知引用模式：{ref.mode}")
            reference_values[(unit.target, unit.kind)] = bindings

        synthesized: list[_Synthesized] = []
        future_flags_cache: dict[int, int] = {}
        for unit, resolved, original_impl, raw in prepared:
            namespace = dict(vars(resolved.module))
            bindings = reference_values[(unit.target, unit.kind)]
            namespace.update(bindings)
            namespace["__funcpatch_original__"] = original_impl
            module_key = id(resolved.module)
            if module_key not in future_flags_cache:
                future_flags_cache[module_key] = _future_flags(resolved.module)
            try:
                code = compile(
                    unit.payload,
                    f"<funcpatch:{unit.target}>",
                    "exec",
                    flags=future_flags_cache[module_key],
                    dont_inherit=True,
                )
                exec(code, namespace)
            except Exception as exc:
                raise PatchRejectedError(f"合成失败：{unit.target}: {exc}") from exc
            fallback_name = unit.path.split(".")[-1]
            actual_name = _payload_definition_name(unit.payload, fallback_name)
            if actual_name not in namespace and fallback_name in namespace:
                actual_name = fallback_name
            if actual_name not in namespace:
                raise PatchRejectedError(f"合成失败：{unit.target} 未定义替代实现")
            value = namespace[actual_name]
            if unit.kind == "classmethod":
                fn = value.__func__ if isinstance(value, (classmethod, staticmethod)) else value
                replacement: Any = classmethod(fn)
                binding_value = fn
            elif unit.kind == "staticmethod":
                fn = value.__func__ if isinstance(value, (classmethod, staticmethod)) else value
                replacement = staticmethod(fn)
                binding_value = fn
            elif unit.kind in {"property_get", "property_set", "property_delete"}:
                if isinstance(value, property):
                    if unit.kind == "property_get":
                        fn = value.fget
                    elif unit.kind == "property_set":
                        fn = value.fset
                    else:
                        fn = value.fdel
                else:
                    fn = value
                replacement = fn
                binding_value = fn
            else:
                if isinstance(value, (classmethod, staticmethod)):
                    fn = value.__func__
                elif isinstance(value, property):
                    fn = value.fget
                else:
                    fn = value
                replacement = fn
                binding_value = fn
            if binding_value is None:
                raise PatchRejectedError(f"合成失败：{unit.target} 替代实现为空")
            synthesized.append(
                _Synthesized(
                    unit=unit,
                    resolved=resolved,
                    original_impl=original_impl,
                    original_raw=raw,
                    namespace=namespace,
                    actual_name=actual_name,
                    replacement=replacement,
                    binding_value=binding_value,
                    references=unit.references,
                )
            )

        # 替换引用：同批替代实现互相改绑；已生效单元的改绑延后到本批写入成功后执行，
        # 避免写入失败或占用竞争把已生效实现指向未生效的函数。
        replacement_by_target: dict[str, Any] = {}
        for entry in self._entries:
            replacement_by_target[entry.unit.target] = entry.binding_value
        for item in synthesized:
            replacement_by_target[item.unit.target] = item.binding_value

        for item in synthesized:
            for ref in item.references:
                if ref.mode != "replace":
                    continue
                target_value = replacement_by_target.get(ref.target)
                if target_value is not None and ref.name:
                    item.namespace[ref.name] = target_value
        existing_rebinds: list[tuple[dict[str, Any], str, Any]] = []
        for entry in self._entries:
            for ref in entry.references:
                if ref.mode == "replace" and ref.name:
                    target_value = replacement_by_target.get(ref.target)
                    if target_value is not None:
                        existing_rebinds.append((entry.namespace, ref.name, target_value))
        return synthesized, existing_rebinds

    def _apply_batch(self, pending: list[PatchUnit]) -> None:
        # 先检查占用冲突，避免在已生效目标上做无意义的基线校验
        with _CLAIM_LOCK:
            for unit in pending:
                key = claim_key(unit.target, unit.kind)
                existing = _CLAIMS.get(key)
                if not _claim_alive(existing):
                    if existing is not None:
                        del _CLAIMS[key]
                    continue
                assert existing is not None
                if existing[1]() is not self:
                    raise ConflictError(f"目标 {key} 已被其它清单占用（owner={existing[0]}）")
        synthesized, existing_rebinds = self._validate_and_synthesize(pending)

        reserved: list[str] = []
        with _CLAIM_LOCK:
            for item in synthesized:
                key = claim_key(item.unit.target, item.unit.kind)
                existing = _CLAIMS.get(key)
                if not _claim_alive(existing):
                    if existing is not None:
                        del _CLAIMS[key]
                    existing = None
                if existing is not None and existing[1]() is not self:
                    raise ConflictError(f"目标 {key} 已被其它清单占用（owner={existing[0]}）")
                if existing is None:
                    reserved.append(key)
            for key in reserved:
                _CLAIMS[key] = (self.manifest.owner, weakref.ref(self))
                self._owned_claims.add(key)

        written: list[_Applied] = []
        try:
            for item in synthesized:
                container = item.resolved.container
                attr = item.resolved.attr
                original_raw = item.original_raw
                entry = _Applied(
                    unit=item.unit,
                    container=container,
                    attr=attr,
                    original_raw=original_raw,
                    namespace=item.namespace,
                    actual_name=item.actual_name,
                    replacement=item.replacement,
                    binding_value=item.binding_value,
                    references=item.references,
                )
                if item.unit.kind == "classmethod":
                    setattr(container, attr, classmethod(item.binding_value))
                elif item.unit.kind == "staticmethod":
                    setattr(container, attr, staticmethod(item.binding_value))
                elif item.unit.kind in {"property_get", "property_set", "property_delete"}:
                    current = inspect.getattr_static(container, attr, None)
                    current_property = current if isinstance(current, property) else None
                    fget = (
                        item.binding_value
                        if item.unit.kind == "property_get"
                        else (current_property.fget if current_property else None)
                    )
                    fset = (
                        item.binding_value
                        if item.unit.kind == "property_set"
                        else (current_property.fset if current_property else None)
                    )
                    fdel = (
                        item.binding_value
                        if item.unit.kind == "property_delete"
                        else (current_property.fdel if current_property else None)
                    )
                    doc = current_property.__doc__ if current_property else None
                    setattr(container, attr, property(fget, fset, fdel, doc))
                else:
                    setattr(container, attr, item.binding_value)
                written.append(entry)

                if (
                    isinstance(container, types.ModuleType)
                    and item.unit.top_level
                    and inspect.isfunction(item.original_impl)
                ):
                    entry.undo_actions.extend(
                        _rebind_loaded_references(
                            container, attr, item.original_impl, item.binding_value
                        )
                    )
        except Exception as exc:
            self._rollback_entries(written)
            self._release_claims(reserved)
            raise PatchRejectedError(f"写入失败：{exc}") from exc

        self._entries.extend(written)
        for entry in written:
            self._applied_keys.add((entry.unit.target, entry.unit.kind))
        for namespace, name, value in existing_rebinds:
            namespace[name] = value
        logger.info(
            "已应用补丁 owner=%s 单元=%s",
            self.manifest.owner,
            [entry.unit.target for entry in written],
        )

    def _rollback_entries(self, entries: list[_Applied]) -> None:
        for entry in reversed(entries):
            for undo in reversed(entry.undo_actions):
                try:
                    undo()
                except Exception:
                    logger.exception("回滚引用改绑失败：%s", entry.unit.target)
            try:
                setattr(entry.container, entry.attr, entry.original_raw)
            except Exception:
                logger.exception("回滚目标失败：%s", entry.unit.target)

    def _release_claims(self, keys: list[str] | None = None) -> None:
        with _CLAIM_LOCK:
            targets = list(keys) if keys is not None else list(self._owned_claims)
            for key in targets:
                held = _CLAIMS.get(key)
                if held is not None and (held[1]() is self or held[1]() is None):
                    del _CLAIMS[key]
                self._owned_claims.discard(key)

    def revert_all(self) -> int:
        with self._lock:
            entries = list(reversed(self._entries))
            if not entries:
                self._release_claims()
                return 0
            self._rollback_entries(entries)
            for entry in entries:
                self._applied_keys.discard((entry.unit.target, entry.unit.kind))
            self._entries.clear()
            self._release_claims()
            logger.info("已回滚补丁 owner=%s 单元=%d", self.manifest.owner, len(entries))
            return len(entries)
