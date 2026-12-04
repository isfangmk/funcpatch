"""运行时注册表：两阶段绑定 + 单一生效不变式 + 可回滚状态机。

设计要点：
- 补丁单元是 PatchManifest 里的 SymbolUnit（稳定 symbol_id 身份锚点）
- 两阶段 apply：阶段一在目标命名空间合成并替换实现，阶段二校验依赖绑定——
  递归/互调/旧名解析到同一批 replacement，不丢失依赖
- payload 是 head 版本无损源码副本（LibCST 提取，保留装饰器/注释/格式）
- 目标属性之外，只有真正引用原函数的 from-import 别名会被重绑定；
  定义处与装饰包装器不受影响，延迟导入的别名通过导入钩子补绑。
"""

from __future__ import annotations

import importlib
import sys
import threading
from dataclasses import dataclass, field
from typing import Any

import wrapt
import wrapt.patches as wrapt_patches

from ._claims import claim_target, release_target
from ._hash import canonical_hash, source_of
from ._manifest import PatchManifest, SymbolUnit
from .audit import _timestamp
from .exceptions import ConflictError, PatchRejectedError

resolve_path = wrapt_patches.resolve_path


@dataclass
class _AppliedUnit:
    unit: SymbolUnit
    parent: Any
    attr: str
    original: Any
    installed: Any
    # 被重绑定的别名：[(namespace, attr)]，回滚时精确还原
    aliases: list[tuple[dict[str, Any], str]] = field(default_factory=list)


def _is_definition_binding(namespace: dict[str, Any], name: str, original: Any) -> bool:
    """判断某全局绑定是否为原函数的定义处，而非 from-import 别名。"""
    module = getattr(original, "__module__", None)
    qualname = getattr(original, "__qualname__", None)
    if module and qualname:
        if namespace.get("__name__") == module and name == qualname.split(".")[-1]:
            return True
    return False


def _rebind_aliases(
    original: Any, replacement: Any, *, skip_module: str | None = None
) -> list[tuple[dict[str, Any], str]]:
    """重绑定已加载模块中的 from-import 别名，返回实际改写的绑定。

    只处理对象身份完全一致的绑定；函数定义处与 functools.wraps 包装器都不算别名。
    """
    changed: list[tuple[dict[str, Any], str]] = []
    for module in list(sys.modules.values()):
        if module is None:
            continue
        if skip_module and getattr(module, "__name__", "") == skip_module:
            continue
        namespace = vars(module)
        for name, value in list(namespace.items()):
            if value is not original:
                continue
            if _is_definition_binding(namespace, name, original):
                continue
            namespace[name] = replacement
            changed.append((namespace, name))
    return changed


@dataclass
class Registry:
    manifest: PatchManifest
    strict: bool = False
    owner: str = ""  # 当前部署选中的 owner
    _applied: dict[str, _AppliedUnit] = field(default_factory=dict, repr=False)
    _namespace: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    _audit: Any = field(default=None, repr=False)  # AuditReport，由调用方注入

    def validate(self) -> list[str]:
        problems: list[str] = []
        if self.owner and self.manifest.owner and self.owner != self.manifest.owner:
            problems.append(f"owner mismatch: 配置={self.owner} 清单={self.manifest.owner}")
        for unit in self.manifest.units:
            if not unit.payload:
                problems.append(f"{unit.symbol_id}: 缺少 payload")
            if not unit.expect_base_hash:
                problems.append(f"{unit.symbol_id}: 缺少 expect_base_hash")
            if not unit.locator.module or not unit.locator.attr_path:
                problems.append(f"{unit.symbol_id}: 缺少目标定位")
        for u in self.manifest.uncertainties:
            if u.policy == "reject":
                problems.append(f"未解析动态引用 {u.kind} @ {u.site}")
        return problems

    def _target_namespace(self, unit: SymbolUnit) -> dict[str, Any]:
        """目标模块命名空间，作为合成函数的 globals。"""
        return vars(importlib.import_module(unit.locator.module))

    def _check_base_hash(self, unit: SymbolUnit, parent: Any, attr: str) -> str | None:
        try:
            _parent, _attr, original = resolve_path(parent, attr)
        except Exception as exc:
            return f"目标解析失败: {exc}"
        raw: Any = original
        kind = unit.locator.descriptor_kind
        if isinstance(raw, (classmethod, staticmethod)):
            raw = raw.__func__
        if isinstance(raw, property):
            if kind == "property_set":
                raw = raw.fset
            elif kind == "property_delete":
                raw = raw.fdel
            else:
                raw = raw.fget
        if raw is None or not callable(raw):
            return f"目标 {unit.locator.target} 不含可校验的实现"
        source = source_of(raw)
        if source is None:
            return f"目标 {unit.locator.target} 的实现源码不可读取"
        actual = canonical_hash(source)
        if actual != unit.expect_base_hash:
            return f"hash mismatch: expect={unit.expect_base_hash} actual={actual}"
        return None

    def _resolve_parent(self, unit: SymbolUnit) -> tuple[Any, str]:
        """解析目标父对象与属性名（不执行任何代码）。"""
        module = importlib.import_module(unit.locator.module)
        parent: Any = module
        for seg in unit.locator.path[:-1]:
            parent = getattr(parent, seg)
        return parent, unit.locator.path[-1]

    def _make_replacement(self, unit: SymbolUnit, original: Any = None) -> Any:
        """在目标命名空间合成 replacement。

        exec 在模块 globals 的独立浅拷贝里执行；依赖按名字从目标模块解析。
        property 的 setter/deleter 目标用原对象的对应部分做原实现引用。
        """
        target_globals = self._target_namespace(unit)
        namespace = dict(target_globals)
        self._namespace[unit.symbol_id] = namespace
        kind = unit.locator.descriptor_kind
        if isinstance(original, property):
            callable_original = (
                original.fset
                if kind == "property_set"
                else original.fdel
                if kind == "property_delete"
                else original.fget
            )
        else:
            callable_original = original
        if callable_original is not None and callable(callable_original):
            namespace["__funcpatch_original__"] = callable_original

        exec(compile(unit.payload, f"<funcpatch:{unit.symbol_id}>", "exec"), namespace)
        replacement = namespace.get(unit.name.split(".")[-1])
        descriptor = isinstance(replacement, (property, classmethod, staticmethod))
        if not callable(replacement) and not descriptor:
            raise PatchRejectedError(unit.locator.target, "合成失败：不可调用")
        if replacement is original or replacement is callable_original:
            raise PatchRejectedError(unit.locator.target, "合成失败：payload 未定义替代实现")

        if isinstance(original, property):
            from typing import cast

            fget = cast(Any, original.fget)
            fset = cast(Any, original.fset)
            fdel = cast(Any, original.fdel)
            if kind == "property_set":
                fset = cast(
                    Any, replacement.fset if isinstance(replacement, property) else replacement
                )
            elif kind == "property_delete":
                fdel = cast(
                    Any, replacement.fdel if isinstance(replacement, property) else replacement
                )
            else:
                fget = cast(
                    Any, replacement.fget if isinstance(replacement, property) else replacement
                )
            return property(
                cast(Any, fget) if callable(fget) else None,
                cast(Any, fset) if callable(fset) else None,
                cast(Any, fdel) if callable(fdel) else None,
                original.__doc__,
            )
        return replacement

    def _part(self, unit: SymbolUnit) -> str:
        """目标占用的 property 部分。"""
        kind = unit.locator.descriptor_kind
        if kind == "property_set":
            return "set"
        if kind == "property_delete":
            return "delete"
        return "get"

    def phase1_install(self, targets: set[str] | None = None) -> list[str]:
        """安装补丁，返回本次新增的 symbol_id 列表。"""
        installed: list[str] = []
        with self._lock:
            for unit in self.manifest.units:
                if targets is not None and unit.locator.target not in targets:
                    continue
                if unit.symbol_id in self._applied:
                    continue
                parent, attr = self._resolve_parent(unit)
                part = self._part(unit)
                if not claim_target(
                    unit.locator.target, self.manifest.owner, self, property_part=part
                ):
                    raise ConflictError(f"目标已被占用: {unit.locator.target}")
                try:
                    problem = self._check_base_hash(unit, parent, attr)
                    if problem:
                        raise PatchRejectedError(unit.locator.target, problem)
                    original = getattr(parent, attr)
                    replacement = self._make_replacement(unit, original)
                    wrapt.apply_patch(parent, attr, replacement)
                    aliases = _rebind_aliases(
                        original, replacement, skip_module=unit.locator.module
                    )
                    applied = _AppliedUnit(unit, parent, attr, original, replacement, aliases)
                    self._applied[unit.symbol_id] = applied
                    installed.append(unit.symbol_id)
                except Exception:
                    release_target(unit.locator.target, self, property_part=part)
                    self._rollback_ids([unit.symbol_id])
                    raise
        return installed

    def phase2_bind(
        self, targets: set[str] | None = None, *, unit_ids: set[str] | None = None
    ) -> None:
        """校验本次应用单元的依赖绑定与外部 hash。"""
        for unit in self.manifest.units:
            if targets is not None and unit.locator.target not in targets:
                continue
            if unit_ids is not None and unit.symbol_id not in unit_ids:
                continue
            namespace = self._namespace.get(unit.symbol_id, {})
            for dep in unit.deps:
                if dep.resolution == "by_value" and dep.name not in namespace:
                    import builtins

                    if hasattr(builtins, dep.name):
                        continue
                    raise PatchRejectedError(
                        unit.locator.target, f"依赖 {dep.name} 未在目标命名空间解析"
                    )

        # 只校验本次目标真正引用的外部依赖，避免无关漂移阻断部分应用。
        used: set[str] = set()
        for unit in self.manifest.units:
            if targets is not None and unit.locator.target not in targets:
                continue
            if unit_ids is not None and unit.symbol_id not in unit_ids:
                continue
            used.update(
                dep.target for dep in unit.deps if dep.resolution == "by_reference" and dep.target
            )
        for ext in self.manifest.externals:
            if not ext.expect_hash or ext.external_id not in used:
                continue
            try:
                module = importlib.import_module(ext.module)
                obj: Any = module
                for seg in ext.qualname.split("."):
                    obj = getattr(obj, seg)
            except (ImportError, AttributeError) as exc:
                raise PatchRejectedError(
                    ext.module, f"外部依赖 {ext.external_id} 不可解析"
                ) from exc
            source = source_of(obj) if callable(obj) else None
            if source is None:
                continue
            actual = canonical_hash(source)
            if actual != ext.expect_hash:
                raise PatchRejectedError(
                    ext.module,
                    f"外部依赖 hash mismatch: {ext.external_id} "
                    f"expect={ext.expect_hash} actual={actual}",
                )

    def apply(self, targets: set[str] | None = None) -> bool:
        """应用补丁。targets 给定时只应用这些目标（其余留给后续 hook）。"""
        problems = self.validate()
        if problems:
            self._record_rejection("; ".join(problems))
            if self.strict:
                raise PatchRejectedError("<manifest>", "; ".join(problems))
            return False
        installed: list[str] = []
        try:
            installed = self.phase1_install(targets)
            self.phase2_bind(targets, unit_ids=set(installed))
        except Exception as exc:
            self._record_rejection(str(exc))
            # 只回滚本次新增，保留此前已成功应用的目标。
            self._rollback_ids(installed)
            if self.strict:
                raise
            return False
        if self._audit is not None:
            for symbol_id in installed:
                applied = self._applied.get(symbol_id)
                if applied is None:
                    continue
                self._audit.entries.append(
                    {
                        "owner": self.manifest.owner,
                        "target": applied.unit.locator.target,
                        "at": _timestamp(),
                    }
                )
        return True

    def _record_rejection(self, reason: str) -> None:
        if self._audit is not None:
            self._audit.rejections.append(
                {
                    "owner": self.manifest.owner,
                    "target": "<manifest>",
                    "reason": reason,
                    "at": _timestamp(),
                }
            )

    def _restore(self, applied: _AppliedUnit) -> None:
        """还原一个单元：目标属性与所有被重绑定的别名。"""
        wrapt.apply_patch(applied.parent, applied.attr, applied.original)
        # 按 replacement 对象身份扫描所有已加载模块：这既能还原 apply 时记录的别名，
        # 也能覆盖 apply 之后才导入、绑定到 replacement 的延迟别名。
        # replacement 是每单元独有对象，按身份还原不会误伤其他注册表的补丁。
        for module in list(sys.modules.values()):
            if module is None:
                continue
            namespace = vars(module)
            for name, value in list(namespace.items()):
                if value is applied.installed:
                    namespace[name] = applied.original
        release_target(applied.unit.locator.target, self, property_part=self._part(applied.unit))

    def _rollback_ids(self, symbol_ids: list[str]) -> None:
        """回滚指定单元，保留其他已应用单元。"""
        with self._lock:
            for symbol_id in reversed(symbol_ids):
                applied = self._applied.pop(symbol_id, None)
                if applied is not None:
                    self._restore(applied)
                self._namespace.pop(symbol_id, None)

    def revert_all(self) -> int:
        """回滚本注册表所有补丁。"""
        with self._lock:
            ids = list(self._applied)
            self._rollback_ids(ids)
            return len(ids)

    def is_applied(self, symbol_id: str) -> bool:
        return symbol_id in self._applied

    def transaction(self) -> TransactionContext:
        """事务上下文：块内异常时回滚到进入前的状态。"""
        return TransactionContext(self)


class TransactionContext:
    """事务上下文实现。"""

    def __init__(self, registry: Registry) -> None:
        self.registry = registry
        self._before: set[str] = set()

    def __enter__(self) -> Registry:
        self._before = set(self.registry._applied)
        return self.registry

    def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
        if exc_type is not None:
            added = set(self.registry._applied) - self._before
            self.registry._rollback_ids(list(added))
        return False
