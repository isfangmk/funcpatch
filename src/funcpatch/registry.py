"""运行时注册表：先全部校验并合成，再统一安装；失败不留半成品。

一个目标在进程内只归一份清单所有：占用表用弱引用记录持有者，跨 Registry
实例同样成立，冲突时拒绝而不是覆盖。

替换实现的依赖按清单里声明的引用逐个绑定：
- mode=replace：引用的是本清单里的另一个替换单元，绑定到替换后的实现，
  递归与互调因此自然成立
- mode=verify：引用的是目标环境里的符号，绑定到目标环境的对象，并按基线
  指纹校验，漂移则整份清单拒绝

绑定先于合成，装饰器与默认值在合成时就能解析到依赖。
"""

from __future__ import annotations

import importlib
import logging
import sys
import threading
import weakref
from dataclasses import dataclass, field
from typing import Any

from .exceptions import ConflictError, PatchRejectedError, TargetNotFoundError
from .fingerprint import fingerprint, source_of
from .manifest import REPLACE, VERIFY, PatchManifest, PatchUnit, claim_key
from .resolve import ResolvedTarget, resolve
from .sources import PROPERTY_DELETE, PROPERTY_GET, PROPERTY_KINDS, PROPERTY_SET

logger = logging.getLogger("funcpatch.registry")

ORIGINAL = "__funcpatch_original__"

_CLAIM_LOCK = threading.RLock()
_CLAIMS: dict[str, tuple[str, weakref.ReferenceType[Any]]] = {}


def claims_snapshot() -> dict[str, str]:
    """当前进程的目标占用：占用键 -> 清单 owner。"""
    with _CLAIM_LOCK:
        return {key: owner for key, (owner, ref) in _CLAIMS.items() if ref() is not None}


def clear_claim(target: str, kind: str = "function") -> bool:
    """强制释放一个占用（目标已被外部改动时使用）。"""
    with _CLAIM_LOCK:
        return _CLAIMS.pop(claim_key(target, kind), None) is not None


def _claim(key: str, owner: str, registry: Any) -> bool:
    with _CLAIM_LOCK:
        holder = _CLAIMS.get(key)
        if holder is not None:
            live = holder[1]()
            if live is not None and live is not registry:
                return False
        _CLAIMS[key] = (owner, weakref.ref(registry))
        return True


def _release(key: str, registry: Any) -> None:
    with _CLAIM_LOCK:
        holder = _CLAIMS.get(key)
        if holder is not None and holder[1]() is registry:
            del _CLAIMS[key]


@dataclass
class _Prepared:
    unit: PatchUnit
    resolved: ResolvedTarget
    namespace: dict[str, Any]
    replacement: Any = None  # exec 出的原始结果（可能是描述符）
    function: Any = None  # 替换后的底层函数


@dataclass
class _Applied:
    unit: PatchUnit
    resolved: ResolvedTarget
    installed: Any
    # 单元的合成命名空间：后续应用其它模块时，指向它们的名字要在这里改绑
    namespace: dict[str, Any]
    aliases: list[tuple[dict[str, Any], str]] = field(default_factory=list)


def _rebind_aliases(original: Any, installed: Any, defining_module: str) -> list[tuple[dict, str]]:
    """其它模块里 `from ... import 目标` 留下的旧绑定一并指向替换实现。"""
    changed: list[tuple[dict, str]] = []
    for module in list(sys.modules.values()):
        if module is None or getattr(module, "__name__", "") == defining_module:
            continue
        namespace = vars(module)
        for name, value in list(namespace.items()):
            if value is original:
                namespace[name] = installed
                changed.append((namespace, name))
    return changed


def _with_part(prop: property, kind: str, function: Any) -> property:
    """复制一个 property，只换掉其中一个部分。"""
    parts = {PROPERTY_GET: prop.fget, PROPERTY_SET: prop.fset, PROPERTY_DELETE: prop.fdel}
    parts[kind] = function
    return property(parts[PROPERTY_GET], parts[PROPERTY_SET], parts[PROPERTY_DELETE])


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


class Registry:
    """一份清单的运行期状态。"""

    def __init__(
        self,
        manifest: PatchManifest,
        *,
        selected_owner: str = "",
        strict: bool = False,
    ) -> None:
        self.manifest = manifest
        self.selected_owner = selected_owner
        self.strict = strict
        # 占用键 -> 已安装记录；property 的每个部分是独立的键
        self._applied: dict[str, _Applied] = {}
        # 任一次应用失败后锁定：已装了一部分再继续装其它模块会留下半个清单。
        self._failure: str | None = None
        self._lock = threading.RLock()

    # ---- 状态 ----

    @property
    def applied_targets(self) -> tuple[str, ...]:
        return tuple(record.unit.target for record in self._applied.values())

    def is_applied(self, target: str) -> bool:
        return any(record.unit.target == target for record in self._applied.values())

    # ---- 校验 ----

    def check(self) -> list[str]:
        """静态校验清单自身：不导入目标模块。"""
        problems: list[str] = []
        owner = self.manifest.owner
        if not owner:
            problems.append("清单没有 owner：无法判定归属，拒绝应用")
        elif self.selected_owner and self.selected_owner != owner:
            problems.append(f"owner 未命中：选中 {self.selected_owner!r}，清单属于 {owner!r}")
        seen: set[str] = set()
        kinds: dict[str, set[str]] = {}
        for unit in self.manifest.units:
            # property 的 getter/setter/deleter 共用一个 target，按种类区分。
            key = claim_key(unit.target, unit.kind)
            if key in seen:
                problems.append(f"{unit.target}（{unit.kind}）: 清单内重复")
            seen.add(key)
            kinds.setdefault(unit.target, set()).add(unit.kind)
            if not unit.payload.strip():
                problems.append(f"{unit.target}: 缺少替代实现")
            if not unit.base_fingerprint:
                problems.append(f"{unit.target}: 缺少基线指纹")
            for ref in unit.references:
                if ref.mode not in (REPLACE, VERIFY):
                    problems.append(f"{unit.target}: 引用 {ref.target} 的模式 {ref.mode!r} 未知")
                elif ref.mode == REPLACE and self.manifest.unit_for(ref.target) is None:
                    problems.append(f"{unit.target}: 引用的替换目标 {ref.target} 不在清单中")
        for uncertainty in self.manifest.uncertainties:
            if uncertainty.policy == "reject":
                problems.append(f"未解析的动态引用 {uncertainty.kind} @ {uncertainty.site}")
        for target, unit_kinds in kinds.items():
            # 同一个属性不可能既是 property 的某一部分、又是别的描述符。
            if unit_kinds & PROPERTY_KINDS and unit_kinds - PROPERTY_KINDS:
                problems.append(f"{target}: property 各部分不能与非 property 单元混用")
        return problems

    # ---- 应用 ----

    def apply(self, modules: set[str] | None = None) -> bool:
        """应用清单。modules 给定时只应用这些模块里的单元（延迟加载用）。

        strict 模式下失败抛异常，否则返回 False。
        """
        with self._lock:
            if self._failure is not None:
                logger.error(
                    "清单 %s 之前已应用失败，拒绝继续：%s", self.manifest.owner, self._failure
                )
                if self.strict:
                    raise PatchRejectedError("<manifest>", self._failure)
                return False
            problems = self.check()
            if problems:
                reason = "; ".join(problems)
                self._failure = reason
                logger.error("清单 %s 不可应用：%s", self.manifest.owner, reason)
                if self.strict:
                    raise PatchRejectedError("<manifest>", reason)
                return False
            pending = [
                u
                for u in self.manifest.units
                if claim_key(u.target, u.kind) not in self._applied
                and (modules is None or u.module in modules)
            ]
            if not pending:
                return True
            try:
                prepared = self._prepare(pending)
                self._commit(prepared)
            except Exception as exc:
                self._failure = str(exc)
                if isinstance(exc, (PatchRejectedError, ConflictError, TargetNotFoundError)):
                    logger.error("清单 %s 应用失败：%s", self.manifest.owner, exc)
                else:
                    logger.exception("清单 %s 应用出现未预期错误", self.manifest.owner)
                if self.strict:
                    raise
                return False
            for item in prepared:
                logger.info(
                    "补丁生效：owner=%s target=%s kind=%s",
                    self.manifest.owner,
                    item.unit.target,
                    item.unit.kind,
                )
            return True

    def _prepare(self, units: list[PatchUnit]) -> list[_Prepared]:
        """校验、绑定依赖、合成替换实现；不改任何目标。"""
        prepared: list[_Prepared] = []
        claimed: list[str] = []
        try:
            for unit in units:
                claimed.append(claim_key(unit.target, unit.kind))
                prepared.append(self._resolve_unit(unit))
            by_target = {item.unit.target: item for item in prepared}
            for item in prepared:
                self._bind_references(item, by_target)
            for item in prepared:
                self._synthesize(item)
            for item in prepared:
                self._bind_replacements(item, by_target)
            self._propagate(prepared)
        except Exception:
            # 校验失败的那个单元也占过位（它没进 prepared），按占用键逐个释放。
            for key in claimed:
                _release(key, self)
            raise
        return prepared

    def _resolve_unit(self, unit: PatchUnit) -> _Prepared:
        key = claim_key(unit.target, unit.kind)
        if not _claim(key, self.manifest.owner, self):
            raise ConflictError(f"目标已被其它清单占用：{unit.target}（{unit.kind}）")
        resolved = resolve(unit.target, unit.kind)
        source = source_of(resolved.function)
        if source is None:
            raise PatchRejectedError(unit.target, "目标实现源码不可读取，无法校验基线")
        actual = fingerprint(source)
        if actual != unit.base_fingerprint:
            raise PatchRejectedError(
                unit.target, f"基线漂移：expect={unit.base_fingerprint} actual={actual}"
            )
        namespace = dict(vars(importlib.import_module(unit.module)))
        namespace[ORIGINAL] = resolved.function
        return _Prepared(unit, resolved, namespace)

    def _bind_references(self, item: _Prepared, by_target: dict[str, _Prepared]) -> None:
        """按引用绑定名字：replace 先绑原实现（合成后改绑），verify 校验后绑定。"""
        for ref in item.unit.references:
            if ref.mode == REPLACE:
                other = by_target.get(ref.target)
                installed = self._applied.get(claim_key(ref.target, ref.kind))
                if other is not None:
                    bound = other.resolved.function
                elif installed is not None:
                    # 目标已由本注册表在更早的批次装好：直接绑到它的替换实现。
                    bound = _underlying(installed.installed, ref.kind)
                else:
                    # 尚未应用：先绑当前实现，等它被应用时由 _propagate 改绑。
                    bound = resolve(ref.target, ref.kind).function
                if ref.name:
                    item.namespace[ref.name] = bound
                continue
            resolved = resolve(ref.target, ref.kind, callable_required=False)
            if ref.base_fingerprint:
                if resolved.function is None:
                    raise PatchRejectedError(
                        item.unit.target, f"依赖 {ref.target} 不可解析，无法校验"
                    )
                source = source_of(resolved.function)
                if source is None:
                    raise PatchRejectedError(
                        item.unit.target, f"依赖 {ref.target} 的源码不可读取，无法校验"
                    )
                actual = fingerprint(source)
                if actual != ref.base_fingerprint:
                    raise PatchRejectedError(
                        item.unit.target,
                        f"依赖漂移 {ref.target}：expect={ref.base_fingerprint} actual={actual}",
                    )
            if ref.name:
                item.namespace[ref.name] = (
                    resolved.owner if resolved.function is None else resolved.function
                )

    def _synthesize(self, item: _Prepared) -> None:
        unit = item.unit
        try:
            exec(compile(unit.payload, f"<funcpatch:{unit.target}>", "exec"), item.namespace)
        except Exception as exc:
            raise PatchRejectedError(unit.target, f"替代实现执行失败：{exc}") from exc
        name = unit.path.rpartition(".")[2]
        replacement = item.namespace.get(name)
        if replacement is None:
            raise PatchRejectedError(unit.target, f"替代实现没有定义 {name}")
        function = _underlying(replacement, unit.kind)
        if not callable(function) or function is item.resolved.function:
            raise PatchRejectedError(unit.target, "替代实现不可调用或与原实现相同")
        item.replacement = replacement
        item.function = function

    def _bind_replacements(self, item: _Prepared, by_target: dict[str, _Prepared]) -> None:
        """合成完成后，把指向本清单其它单元的名字改绑到替换实现。

        顶层函数按名字递归或互调时，名字在调用时才求值，所以此时改绑即可生效；
        类方法经 self / cls 访问，由安装到类上的替换实现自然解析。
        """
        for ref in item.unit.references:
            other = by_target.get(ref.target)
            if ref.mode == REPLACE and ref.name and other is not None:
                item.namespace[ref.name] = other.function
        if item.unit.top_level:
            item.namespace[item.unit.path] = item.function

    def _propagate(self, prepared: list[_Prepared]) -> None:
        """把本批次新装好的替换实现，回填到已应用单元的命名空间里。

        延迟加载时清单按模块分批应用；先应用的替换实现可能引用了后应用单元，
        那些名字要在后者就位时改绑，否则会永久停在原实现上。
        """
        by_target = {item.unit.target: item for item in prepared}
        for record in self._applied.values():
            for ref in record.unit.references:
                if ref.mode != REPLACE or not ref.name:
                    continue
                other = by_target.get(ref.target)
                if other is not None:
                    record.namespace[ref.name] = other.function

    def _commit(self, prepared: list[_Prepared]) -> None:
        """安装阶段：全部单元都已就绪，逐个写入目标。"""
        applied: list[_Applied] = []
        try:
            for item in prepared:
                installed = self._installed_value(item)
                item.resolved.install(installed)
                record = _Applied(
                    unit=item.unit,
                    resolved=item.resolved,
                    installed=installed,
                    namespace=item.namespace,
                    aliases=_rebind_aliases(item.resolved.owner, installed, item.unit.module),
                )
                self._applied[claim_key(item.unit.target, item.unit.kind)] = record
                applied.append(record)
        except Exception:
            for record in reversed(applied):
                self._restore(record)
            for item in prepared:
                _release(claim_key(item.unit.target, item.unit.kind), self)
            raise

    @staticmethod
    def _installed_value(item: _Prepared) -> Any:
        kind = item.unit.kind
        # 同一属性的 getter/setter 可能都在本清单里：基于安装时的当前值重建，
        # 只换掉自己这一部分，不把兄弟部分的替换覆盖回去。
        current = getattr(item.resolved.parent, item.resolved.attr)
        if kind in PROPERTY_KINDS and isinstance(current, property):
            return _with_part(current, kind, item.function)
        if isinstance(item.replacement, (classmethod, staticmethod, property)):
            return item.replacement
        owner = item.resolved.owner
        if isinstance(owner, classmethod):
            return classmethod(item.function)
        if isinstance(owner, staticmethod):
            return staticmethod(item.function)
        return item.function

    # ---- 回滚 ----

    def revert_all(self) -> int:
        """回滚本注册表的全部补丁，返回回滚数量。"""
        with self._lock:
            records = list(self._applied.values())
            for record in reversed(records):
                self._restore(record)
            return len(records)

    def _restore(self, record: _Applied) -> None:
        resolved = record.resolved
        kind = record.unit.kind
        current = getattr(resolved.parent, resolved.attr)
        if (
            kind in PROPERTY_KINDS
            and isinstance(current, property)
            and isinstance(resolved.owner, property)
        ):
            # 只还原自己这一部分，兄弟部分已安装的替换保持不动。
            resolved.install(_with_part(current, kind, resolved.function))
        else:
            resolved.restore()
        for namespace, name in record.aliases:
            if namespace.get(name) is record.installed:
                namespace[name] = record.resolved.owner
        _release(claim_key(record.unit.target, record.unit.kind), self)
        self._applied.pop(claim_key(record.unit.target, record.unit.kind), None)
