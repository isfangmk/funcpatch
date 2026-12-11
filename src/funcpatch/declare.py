"""声明式补丁：用 @patch 把一个函数声明为某个目标的替代实现。

    from funcpatch import patch, manifest_from_functions

    @patch("app.core:compute", owner="client_a")
    def compute(x):
        return x * 2

    manifest = manifest_from_functions()

清单在生成时读取目标模块的当前实现作为基线；部署环境的目标必须与之逐语义
一致，否则校验拒绝。替代实现写在真实 .py 文件里即可，不依赖 git。

替代实现引用的名字分三类处理：
- 本模块里的其它 @patch 声明 → 引用另一个替换单元（REPLACE）
- 目标模块或导入来源里的符号 → 按引用校验（VERIFY），带基线指纹
- 本模块里的其它定义（目标模块没有或已不同）→ 源码随单元一起部署
"""

from __future__ import annotations

import ast
import importlib
import inspect
from collections.abc import Callable
from typing import Any

from .analysis import analyze, module_imports
from .exceptions import GenerationError
from .fingerprint import fingerprint, source_of
from .manifest import REPLACE, PatchManifest, PatchUnit, Reference
from .planning import Baseline, Planner, any_kind
from .resolve import kind_of, parse_target, resolve
from .sources import Definition, declaration_payload, definitions, strip_patch_decorators

_DECLARATION = "__funcpatch_declaration__"


def patch(
    target: str,
    *,
    owner: str,
    kind: str | None = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """把函数声明为 target 的替代实现。

    target 为 "module:attr"；kind 省略时以目标实际的种类为准（classmethod /
    staticmethod / property 各部分由目标决定），普通函数与 async 函数不需要给。
    """
    if not parse_target(target)[1]:
        raise ValueError(f"target 必须是 'module:attr' 形式，收到 {target!r}")
    if not owner:
        raise ValueError("@patch 必须声明 owner")

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        setattr(func, _DECLARATION, (target, owner, kind))
        return func

    return decorator


def _declared(module: Any) -> list[tuple[str, str, str, str | None]]:
    """模块里的 @patch 声明：(属性名, target, owner, kind)。"""
    found: list[tuple[str, str, str, str | None]] = []
    for name, value in vars(module).items():
        declared = getattr(value, _DECLARATION, None)
        if isinstance(declared, tuple):
            target, owner, kind = declared
            found.append((name, target, owner, kind))
    return found


def manifest_from_functions(module: Any = None, *, owner: str = "") -> PatchManifest:
    """收集模块里的 @patch 声明，生成清单。

    module 省略时取调用方模块。owner 省略时要求所有声明属于同一个 owner；
    owner 给定时只收该 owner 的声明。
    """
    if module is None:
        frame = inspect.currentframe()
        caller = frame.f_back if frame is not None else None
        module = inspect.getmodule(caller) if caller is not None else None
    if module is None:
        raise GenerationError("无法确定要扫描的模块，请显式传 module")

    declarations = _declared(module)
    owners = {declared[2] for declared in declarations}
    if not owner and len(owners) > 1:
        raise GenerationError(f"声明属于多个 owner：{sorted(owners)}；请显式传 owner")
    manifest_owner = owner or next(iter(owners), "")

    try:
        module_source = strip_patch_decorators(inspect.getsource(module))
        local_defs = definitions(module_source)
        # 带上包名，相对导入才能折算成绝对模块名。包自身（__init__.py）就是包里
        # 模块的基准，不能再取上一级。
        module_name = getattr(module, "__name__", "")
        package = module_name if hasattr(module, "__path__") else module_name.rpartition(".")[0]
        analysis = analyze(module_source, package)
    except (OSError, TypeError, SyntaxError) as exc:
        raise GenerationError(f"无法读取插件模块 {module!r} 的源码：{exc}") from exc

    # 只把本清单真正包含的声明算作替换单元：其它 owner 的声明不在这份清单里，
    # 对它们的引用应回退为本地定义或按引用校验。
    selected = [item for item in declarations if item[2] == manifest_owner]
    baseline = _targets_baseline({target for _n, target, _o, _k in selected})
    planned = {target for _n, target, _o, _k in selected}
    local_targets = {name: target for name, target, _o, _k in selected}

    units: list[PatchUnit] = []
    uncertainties = []
    # property 的 getter 与 setter 共用一个 target，按显式声明的种类区分。
    seen: dict[tuple[str, str | None], str] = {}
    for name, target, declared_owner, kind in declarations:
        key = (target, kind)
        if key in seen:
            raise GenerationError(
                f"目标 {target!r}（kind={kind!r}）在本模块重复声明（{seen[key]!r} 与 {name!r}）"
            )
        seen[key] = name
        if declared_owner != manifest_owner:
            continue
        planner = Planner(
            host=parse_target(target)[0],
            defs=local_defs,
            analysis=analysis,
            planned=planned,
            baseline=baseline,
            local_targets=local_targets,
        )
        unit, found, unsupported = _build_unit(target, kind, getattr(module, name), name, planner)
        if unsupported:
            raise GenerationError(
                f"{target} 的替代实现依赖目标环境不存在的 "
                f"{', '.join(sorted(set(unsupported)))}；补丁无法在目标模块上部署"
            )
        units.append(unit)
        uncertainties.extend(found)
    return PatchManifest(
        owner=manifest_owner, units=tuple(units), uncertainties=tuple(uncertainties)
    )


def _targets_baseline(targets: set[str]) -> Baseline:
    """声明涉及的目标模块当前源码：VERIFY 引用按它取基线指纹。

    导入来源（插件模块的 import）不在这里：声明期不读它们的源码，部署时由
    目标环境解析，基线指纹为空。
    """
    tables: dict[str, dict[tuple[str, str], Definition]] = {}
    for target in targets:
        module_name = parse_target(target)[0]
        if module_name in tables:
            continue
        try:
            tables[module_name] = definitions(
                inspect.getsource(importlib.import_module(module_name))
            )
        except Exception:
            tables[module_name] = {}

    def definition(module: str, path: str) -> tuple[str, Definition] | None:
        table = tables.get(module)
        return any_kind(table, path) if table else None

    def binds(module: str, name: str) -> bool:
        if module not in tables:
            return False
        if any_kind(tables[module], name) is not None:
            return True
        try:
            imports, _uncertainties = module_imports(
                ast.parse(inspect.getsource(importlib.import_module(module))),
                module.rpartition(".")[0],
            )
        except Exception:
            return False
        return name in imports

    return Baseline(definition=definition, is_module=lambda module: module in tables, binds=binds)


def _build_unit(
    target: str,
    kind: str | None,
    func: Callable[..., Any],
    name: str,
    planner: Planner,
) -> tuple[PatchUnit, list, list]:
    source = source_of(func)
    if source is None:
        raise GenerationError(f"{func!r} 取不到源码：替代实现必须写在真实 .py 文件中")
    attr = parse_target(target)[1][-1]
    code, resolved_kind = declaration_payload(source, kind, name=attr)
    resolved = resolve(target, resolved_kind)
    if kind is None:
        # 替代实现没写描述符装饰器时，以目标实际的种类为准。
        resolved_kind = kind_of(resolved.owner)
    base_source = source_of(resolved.function)
    if base_source is None:
        raise GenerationError(f"目标 {target} 的源码不可读取，无法锚定基线")

    collected = planner.collect(name)
    references = list(collected.references)
    if name != attr:
        # 声明名与目标属性名不同：递归调用自身时按声明名解析。
        references.append(Reference(target, resolved_kind, REPLACE, name))
    return (
        PatchUnit(
            target=target,
            kind=resolved_kind,
            payload="".join(collected.prelude) + code,
            base_fingerprint=fingerprint(base_source),
            references=tuple(references),
        ),
        collected.uncertainties,
        collected.unsupported,
    )
