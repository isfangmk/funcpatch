"""声明式补丁：@patch 与模块内声明收集。"""

from __future__ import annotations

import ast
import builtins
import inspect
import logging
import sys
import types
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .analysis import DYNAMIC_CALLS, analyze
from .exceptions import TargetNotFoundError, ValidationError
from .fingerprint import fingerprint
from .manifest import REPLACE, VERIFY, PatchManifest, PatchUnit, Reference, Uncertainty
from .resolve import (
    classify_raw,
    detect_target_kind,
    implementation_object,
    resolve_target,
    source_for_target,
    source_of_object,
    split_target,
)
from .sources import Definition, definitions, strip_patch_decorators

logger = logging.getLogger("funcpatch.declare")

_DECL_ATTR = "__funcpatch_declarations__"
_ALLOWED_KINDS = frozenset(
    {
        "function",
        "classmethod",
        "staticmethod",
        "property_get",
        "property_set",
        "property_delete",
    }
)
_BUILTIN_NAMES = frozenset(dir(builtins))


@dataclass(frozen=True)
class Declaration:
    """装饰器记录的“哪个函数替换哪个目标”声明。"""

    target: str
    owner: str
    kind: str | None
    function: Any
    name: str


def _underlying_function(obj: Any, kind: str | None, target: str) -> Any:
    """按声明的目标位置选择要提取源码的底层函数。"""
    if isinstance(obj, (classmethod, staticmethod)):
        if kind in {"property_get", "property_set", "property_delete"}:
            raise ValueError(f"目标 {target} 的 kind={kind} 不能用于 {type(obj).__name__} 对象")
        return obj.__func__
    if isinstance(obj, property):
        accessor_kind = kind or "property_get"
        accessors = {
            "property_get": obj.fget,
            "property_set": obj.fset,
            "property_delete": obj.fdel,
        }
        if accessor_kind not in accessors:
            raise ValueError(f"目标 {target} 的 kind={kind} 不能用于 property 对象")
        function = accessors[accessor_kind]
        if function is None:
            raise ValueError(f"目标 {target} 的 property 对象缺少 {accessor_kind} 实现")
        return function
    return obj


def patch(target: str, *, owner: str, kind: str | None = None) -> Callable[[Any], Any]:
    """声明被装饰函数替换 target，并归属于 owner。"""
    try:
        split_target(target)
    except ValueError as exc:
        raise ValueError("target 必须是 module:attr 形式") from exc
    if not owner or not isinstance(owner, str):
        raise ValueError("owner 不能为空")
    if kind is not None and kind not in _ALLOWED_KINDS:
        raise ValueError(f"未知 kind：{kind}")

    def decorator(obj: Any) -> Any:
        function = _underlying_function(obj, kind, target)
        declaration = Declaration(
            target=target,
            owner=owner,
            kind=kind,
            function=function,
            name=getattr(function, "__name__", ""),
        )
        existing: list[Declaration] = list(getattr(function, _DECL_ATTR, ()))
        existing.append(declaration)
        setattr(function, _DECL_ATTR, existing)
        return obj

    return decorator


def _callable_functions(value: Any, seen_classes: set[int]) -> list[Any]:
    if inspect.isfunction(value):
        return [value]
    if isinstance(value, (classmethod, staticmethod)):
        return [value.__func__]
    if isinstance(value, property):
        return [item for item in (value.fget, value.fset, value.fdel) if item is not None]
    if inspect.isclass(value) and id(value) not in seen_classes:
        seen_classes.add(id(value))
        functions: list[Any] = []
        for item in value.__dict__.values():
            functions.extend(_callable_functions(item, seen_classes))
        return functions
    return []


def _module_declarations(module: types.ModuleType) -> list[Declaration]:
    """收集模块命名空间（含类体内）所有可调用对象携带的声明。"""
    found: list[Declaration] = []
    seen: set[int] = set()
    seen_classes: set[int] = set()
    for value in module.__dict__.values():
        for function in _callable_functions(value, seen_classes):
            for declaration in getattr(function, _DECL_ATTR, ()):
                key = id(declaration)
                if key not in seen:
                    seen.add(key)
                    found.append(declaration)
    return found


def _module_source(module: types.ModuleType) -> str:
    try:
        return inspect.getsource(module)
    except (OSError, TypeError) as exc:
        raise ValidationError(f"无法读取声明模块 {module.__name__} 的源码") from exc


def _normalize_code(code: str) -> str:
    lines = code.strip("\n").splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines) + "\n"


def _symbol_info(target_spec: str) -> tuple[str, str]:
    """返回目标环境符号的种类与源码指纹；无法定位时视为未知值。"""
    try:
        current: Any = resolve_target(target_spec).raw
    except Exception:
        return "value", ""
    kind = classify_raw(current)
    if kind == "module":
        return kind, ""
    implementation = implementation_object(current, kind)
    source = source_of_object(implementation)
    return kind, fingerprint(source) if source else ""


def _helper_analysis(
    code: str, kind: str, name: str
) -> tuple[set[str], set[str], list[Uncertainty]]:
    """分析随单元打包的本地助手引用了哪些外部名字与盲区。"""
    function_kinds = {
        "function",
        "class",
        "classmethod",
        "staticmethod",
        "property_get",
        "property_set",
        "property_delete",
    }
    if kind in function_kinds:
        table = analyze(code)
        free: set[str] = set()
        chains: set[str] = set()
        uncertainties: list[Uncertainty] = []
        for key, value in table.free.items():
            if key == name or key.startswith(f"{name}."):
                free.update(value)
        for key, value in table.chains.items():
            if key == name or key.startswith(f"{name}."):
                chains.update(value)
        for item in table.uncertainties:
            if item.site == name or item.site.startswith(f"{name}."):
                uncertainties.append(item)
        return free, chains, uncertainties
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return set(), set(), []
    free = set()
    chains = set()
    uncertainties = []
    seen_uncertainties: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            free.add(node.id)
        elif isinstance(node, ast.Attribute):
            parts: list[str] = []
            current: ast.AST = node
            while isinstance(current, ast.Attribute):
                parts.append(current.attr)
                current = current.value
            if isinstance(current, ast.Name):
                parts.append(current.id)
                parts.reverse()
                chains.add(".".join(parts))
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in DYNAMIC_CALLS
        ):
            uncertainty_kind = DYNAMIC_CALLS[node.func.id]
            if uncertainty_kind not in seen_uncertainties:
                seen_uncertainties.add(uncertainty_kind)
                uncertainties.append(Uncertainty(kind=uncertainty_kind, site=name))
    return free, chains, uncertainties


def _helper_definition(
    definition_table: dict[tuple[str, str], Definition], name: str
) -> Definition | None:
    return (
        definition_table.get((name, "function"))
        or definition_table.get((name, "class"))
        or definition_table.get((name, "value"))
    )


def manifest_from_functions(module: Any = None, *, owner: str = "") -> PatchManifest:
    """收集模块里的 @patch 声明，生成可序列化清单。"""
    if module is None:
        frame = inspect.currentframe()
        caller = frame.f_back if frame is not None else None
        module_name = caller.f_globals.get("__name__", "") if caller is not None else ""
        found_module = sys.modules.get(module_name)
        if found_module is None:
            found_module = types.ModuleType(module_name)
            found_module.__dict__.update(caller.f_globals if caller is not None else {})
        module = found_module

    declarations = _module_declarations(module)
    if not declarations:
        return PatchManifest(owner=owner)

    owners = {declaration.owner for declaration in declarations}
    if not owner and len(owners) > 1:
        raise ValidationError(f"声明包含多个 owner：{sorted(owners)}")

    effective_kinds: dict[int, str] = {}
    seen_keys: set[tuple[str, str]] = set()
    # 重复声明检查在 owner 过滤之前覆盖全部声明，避免跳过其它 owner 后掩盖冲突。
    for declaration in declarations:
        kind = declaration.kind or detect_target_kind(declaration.target)
        effective_kinds[id(declaration)] = kind
        key = (declaration.target, kind)
        if key in seen_keys:
            raise ValidationError(f"重复声明：{declaration.target} [{kind}]")
        seen_keys.add(key)

    manifest_owner = owner if owner else next(iter(owners))
    selected = [declaration for declaration in declarations if declaration.owner == manifest_owner]
    if not selected:
        return PatchManifest(owner=manifest_owner)

    source = _module_source(module)
    package = getattr(module, "__package__", "") or ""
    plugin_module_name = getattr(module, "__name__", "")
    module_analysis = analyze(source, package=package)
    imports = module_analysis.imports
    definition_table = definitions(source)
    definition_order = {key: index for index, key in enumerate(definition_table)}

    declaration_by_name: dict[str, list[Declaration]] = {}
    for declaration in declarations:
        declaration_by_name.setdefault(declaration.name, []).append(declaration)
    for name, value in module.__dict__.items():
        function = value if inspect.isfunction(value) else getattr(value, "__func__", None)
        if function is None:
            continue
        for declaration in getattr(function, _DECL_ATTR, ()):
            entries = declaration_by_name.setdefault(name, [])
            if declaration not in entries:
                entries.append(declaration)

    def build_unit(declaration: Declaration) -> tuple[PatchUnit, list[Uncertainty]]:
        target_module_name, target_path = split_target(declaration.target)
        target_package = target_module_name.split(".")[0]

        def in_target_package(target_spec: str) -> bool:
            spec_module = target_spec.partition(":")[0]
            return spec_module == target_module_name or spec_module.split(".")[0] == target_package

        function_source = source_of_object(declaration.function)
        if function_source is None:
            raise ValidationError(f"无法读取替代实现源码：{declaration.name or declaration.target}")
        cleaned = _normalize_code(strip_patch_decorators(function_source, imports))
        function_analysis = analyze(cleaned)
        if declaration.function.__name__ in function_analysis.free:
            key = declaration.function.__name__
        elif function_analysis.free:
            key = sorted(function_analysis.free)[0]
        else:
            key = ""
        free_names = set(function_analysis.free.get(key, []))
        chains = set(function_analysis.chains.get(key, []))

        prelude_entries: list[tuple[int, str]] = []
        bundled: set[str] = set()
        references: list[Reference] = []
        ref_keys: set[tuple[str, str, str, str, str]] = set()
        uncertainties: list[Uncertainty] = []
        uncertainty_keys: set[tuple[str, str, str]] = set()

        def add_uncertainty(item: Uncertainty) -> None:
            item_key = (item.kind, item.site, item.policy)
            if item_key not in uncertainty_keys:
                uncertainty_keys.add(item_key)
                uncertainties.append(item)

        def add_analysis_uncertainties(items: tuple[Uncertainty, ...]) -> None:
            for item in items:
                site = item.site
                if item.kind != "import_star":
                    site = f"{plugin_module_name}:{site}" if plugin_module_name else site
                add_uncertainty(Uncertainty(kind=item.kind, site=site, policy=item.policy))

        def add_reference(ref: Reference) -> None:
            ref_key = (ref.target, ref.kind, ref.mode, ref.name, ref.base_fingerprint)
            if ref_key not in ref_keys:
                ref_keys.add(ref_key)
                references.append(ref)

        def symbol_info(target_spec: str) -> tuple[str, str]:
            kind, symbol_fingerprint = _symbol_info(target_spec)
            if not in_target_package(target_spec):
                symbol_fingerprint = ""
            return kind, symbol_fingerprint

        def add_symbol_reference(target_spec: str, name: str) -> None:
            kind, symbol_fingerprint = symbol_info(target_spec)
            add_reference(
                Reference(
                    target=target_spec,
                    kind=kind,
                    mode=VERIFY,
                    name=name,
                    base_fingerprint=symbol_fingerprint,
                )
            )

        def bundle_helper(name: str, definition: Definition) -> None:
            if name in bundled:
                return
            bundled.add(name)
            helper_free, _, helper_uncertainties = _helper_analysis(
                definition.code, definition.kind, name
            )
            add_analysis_uncertainties(tuple(helper_uncertainties))
            for helper_name in sorted(helper_free):
                if helper_name in _BUILTIN_NAMES or helper_name == name:
                    continue
                process_free(helper_name)
            order = definition_order.get((definition.path, definition.kind), len(definition_order))
            prelude_entries.append(
                (order, _normalize_code(strip_patch_decorators(definition.code, imports)))
            )

        def process_free(name: str) -> None:
            if not name or name in _BUILTIN_NAMES or name.startswith("__funcpatch"):
                return
            import_target = imports.get(name)
            if import_target:
                if ":" in import_target:
                    add_symbol_reference(import_target, name)
                else:
                    add_reference(
                        Reference(
                            target=import_target,
                            kind="module",
                            mode=VERIFY,
                            name=name,
                            base_fingerprint="",
                        )
                    )
                return
            candidates = declaration_by_name.get(name, [])
            if candidates:
                if any(item.function is declaration.function for item in candidates):
                    return
                selected_target = next((item for item in candidates if item in selected), None)
                if selected_target is not None:
                    add_reference(
                        Reference(
                            target=selected_target.target,
                            kind=effective_kinds[id(selected_target)],
                            mode=REPLACE,
                            name=name,
                            base_fingerprint="",
                        )
                    )
                    return
                # 其它 owner 的声明被过滤后不能留下对它的引用；
                # 同名定义作为本地助手随当前单元一并部署。
                local_other = _helper_definition(definition_table, name)
                if local_other is not None:
                    bundle_helper(name, local_other)
                    return
                add_symbol_reference(candidates[0].target, name)
                return
            local = _helper_definition(definition_table, name)
            if local is not None:
                bundle_helper(name, local)
                return
            target_spec = f"{target_module_name}:{name}"
            kind, symbol_fingerprint = symbol_info(target_spec)
            if symbol_fingerprint or kind in {"function", "class"}:
                add_reference(
                    Reference(
                        target=target_spec,
                        kind=kind,
                        mode=VERIFY,
                        name=name,
                        base_fingerprint=symbol_fingerprint,
                    )
                )
            else:
                add_uncertainty(
                    Uncertainty(
                        kind="unresolved",
                        site=f"{target_module_name}:{target_path}: {name}",
                    )
                )

        add_analysis_uncertainties(function_analysis.uncertainties)
        for free_name in sorted(free_names):
            process_free(free_name)
        for chain in sorted(chains):
            root, _, remainder = chain.partition(".")
            if not remainder:
                continue
            import_target = imports.get(root)
            if not import_target:
                continue
            if ":" in import_target:
                base_module, _, base_attr = import_target.partition(":")
                target_spec = f"{base_module}:{base_attr}.{remainder}"
            else:
                target_spec = f"{import_target}:{remainder}"
            kind, symbol_fingerprint = symbol_info(target_spec)
            if symbol_fingerprint or kind in {"function", "class", "module"}:
                add_reference(
                    Reference(
                        target=target_spec,
                        kind=kind,
                        mode=VERIFY,
                        name="",
                        base_fingerprint=symbol_fingerprint,
                    )
                )
            elif in_target_package(target_spec):
                add_uncertainty(
                    Uncertainty(
                        kind="unresolved",
                        site=f"{target_module_name}:{target_path}: {chain}",
                    )
                )

        kind = effective_kinds[id(declaration)]
        target_source = source_for_target(declaration.target, kind)
        if target_source is None:
            raise TargetNotFoundError(f"目标源码不可读取：{declaration.target}")
        prelude = [code for _order, code in sorted(prelude_entries, key=lambda entry: entry[0])]
        payload = "".join(prelude) + cleaned
        references.sort(key=lambda ref: (ref.target, ref.name, ref.kind, ref.mode))
        unit = PatchUnit(
            target=declaration.target,
            kind=kind,
            payload=payload,
            base_fingerprint=fingerprint(target_source),
            references=tuple(references),
        )
        return unit, uncertainties

    units: list[PatchUnit] = []
    manifest_uncertainties: list[Uncertainty] = [
        item for item in module_analysis.uncertainties if item.kind == "import_star"
    ]
    seen_uncertainties = {(item.kind, item.site, item.policy) for item in manifest_uncertainties}
    for declaration in selected:
        unit, uncertainties = build_unit(declaration)
        units.append(unit)
        for item in uncertainties:
            item_key = (item.kind, item.site, item.policy)
            if item_key not in seen_uncertainties:
                seen_uncertainties.add(item_key)
                manifest_uncertainties.append(item)

    logger.info(
        "生成声明清单 owner=%s 模块=%s 单元=%d 盲区=%d",
        manifest_owner,
        plugin_module_name,
        len(units),
        len(manifest_uncertainties),
    )
    return PatchManifest(
        owner=manifest_owner,
        units=tuple(units),
        uncertainties=tuple(manifest_uncertainties),
    )
