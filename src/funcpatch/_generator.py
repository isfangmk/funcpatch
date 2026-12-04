"""补丁清单生成：commit 范围 -> PatchManifest。

核心算法：
1. 取 (base, head] 的净差异，识别改动符号；
2. 用 LibCST 无损提取 head 版本的完整源码副本（保留装饰器/注释/格式）；
3. 用依赖闭包求所有传递依赖，按 by-value / by-reference 分类；
4. 生成稳定 symbol_id、符号级 rename 映射、hash 三元组；
5. 输出可序列化、可审计的 PatchManifest。

全程只读 git blob，不 import 目标代码。
"""

from __future__ import annotations

import ast
import logging
import subprocess
import textwrap
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import libcst as cst

from ._closure import analyze_dependencies, transitive_closure
from ._git import changed_files, is_source, module_name, read_blob, rev_exists
from ._hash import canonical_hash
from ._manifest import (
    Dep,
    ExternalRef,
    PatchManifest,
    SymbolRename,
    SymbolUnit,
    TargetLocator,
    Uncertainty,
    make_symbol_id,
)

logger = logging.getLogger("funcpatch.generator")


@dataclass(frozen=True)
class _Definition:
    """一个属性路径下的函数定义及其描述符语义。"""

    node: cst.FunctionDef
    symbol_kind: str
    descriptor_kind: str


def _descriptor_kind(decorators: tuple[str, ...]) -> tuple[str, str]:
    """从装饰器推导 (SymbolUnit.kind, TargetLocator.descriptor_kind)。"""
    for decorator in decorators:
        text = decorator.strip().lstrip("@").strip()
        if text == "property":
            return "property_getter", "property_get"
        if text.endswith(".setter"):
            return "property_setter", "property_set"
        if text.endswith(".deleter"):
            return "property_deleter", "property_delete"
    return "function", "function"


def _definition_code(definition: _Definition) -> str:
    """把 CST 定义还原为源码，去掉首尾空行只保留一个结尾换行。"""
    return cst.Module([]).code_for_node(definition.node).strip("\n") + "\n"


def _payload_code(definition: _Definition) -> str:
    """生成可独立 exec 的实现源码。

    setter/deleter 的 ``@attr.setter`` 装饰器依赖外层 property 名字，
    独立执行会 NameError；去掉该装饰器，由部署层包装进 property 的对应部分。
    getter 保留 ``@property``，部署层据此识别描述符类型。
    """
    if definition.symbol_kind in ("property_setter", "property_deleter"):
        kept = [
            d
            for d in definition.node.decorators
            if not any(
                suffix in cst.Module([]).code_for_node(d) for suffix in (".setter", ".deleter")
            )
        ]
        return cst.Module([]).code_for_node(definition.node.with_changes(decorators=kept))
    return cst.Module([]).code_for_node(definition.node)


def _symbols(source: str, module: cst.Module | None = None) -> dict[str, tuple[_Definition, ...]]:
    """提取模块级与类内函数定义，键为属性路径（Class.method）。

    同一属性的 getter/setter/deleter 共用一个键，按出现顺序保存；
    生成单元时再按描述符种类挑出发生变更的那一处。
    """
    if module is None:
        module = cst.parse_module(source)
    found: dict[str, list[_Definition]] = {}

    def decorators_of(node: cst.FunctionDef) -> tuple[str, ...]:
        return tuple(cst.Module([]).code_for_node(d).strip() for d in node.decorators)

    def collect(body: Sequence[cst.CSTNode], prefix: str = "") -> None:
        for stmt in body:
            if isinstance(stmt, cst.FunctionDef):
                decorators = decorators_of(stmt)
                if any("overload" in d for d in decorators):
                    continue
                symbol_kind, descriptor_kind = _descriptor_kind(decorators)
                key = f"{prefix}{stmt.name.value}"
                found.setdefault(key, []).append(_Definition(stmt, symbol_kind, descriptor_kind))
            elif isinstance(stmt, cst.ClassDef):
                # 类本身不是 patch 目标，递归收集其方法
                inner = getattr(stmt.body, "body", ())
                collect(inner, f"{prefix}{stmt.name.value}.")

    collect(module.body)
    return {key: tuple(items) for key, items in found.items()}


def _changed_definition(
    base: tuple[_Definition, ...], head: tuple[_Definition, ...]
) -> tuple[_Definition, str, str] | None:
    """从同名属性的多个定义中选出变更项；getter 优先，至多返回一个。"""
    base_by_kind = {item.descriptor_kind: item for item in base}
    head_by_kind = {item.descriptor_kind: item for item in head}
    for kind in ("property_get", "property_set", "property_delete", "function"):
        before = base_by_kind.get(kind)
        after = head_by_kind.get(kind)
        if before is None or after is None:
            continue
        before_code = _definition_code(before)
        after_code = _definition_code(after)
        if canonical_hash(before_code) != canonical_hash(after_code):
            return after, before_code, after_code
    return None


def _imported_symbols(
    source: str,
    mod: str,
    package: str = "",
    module: cst.Module | None = None,
) -> tuple[dict[str, str], tuple[Uncertainty, ...]]:
    """模块级 import 的绑定名 -> 来源全名，并报告静态分析盲区。

    from app.helpers import helper as h -> {"h": "app.helpers:helper"}
    from . import hlp（包为 app）        -> {"hlp": "app.hlp"}
    import app.helpers as ah            -> {"ah": "app.helpers"}
    """
    if module is None:
        module = cst.parse_module(source)
    if not package:
        package = mod.rpartition(".")[0]
    result: dict[str, str] = {}
    uncertainties: list[Uncertainty] = []

    def bound_name(alias: cst.ImportAlias) -> str:
        if alias.asname is not None:
            return cst.Module([]).code_for_node(alias.asname.name).strip()
        return cst.Module([]).code_for_node(alias.name).strip().split(".")[0]

    def absolute_base(small: cst.ImportFrom) -> str | None:
        """按当前包的层级把相对 import 折算为绝对模块名。"""
        level = len(small.relative)
        if level == 0:
            return cst.Module([]).code_for_node(small.module).strip() if small.module else ""
        # 相对层级 level 表示上溯 level-1 级包；无 module 时导入的是包内子模块。
        parts = package.split(".") if package else []
        up = level - 1
        if up > len(parts):
            return None
        prefix = parts[: len(parts) - up]
        if small.module is not None:
            base = cst.Module([]).code_for_node(small.module).strip()
            return ".".join([*prefix, base])
        return ".".join(prefix)

    for stmt in module.body:
        if not isinstance(stmt, cst.SimpleStatementLine):
            continue
        for small in stmt.body:
            if isinstance(small, cst.ImportFrom):
                base = absolute_base(small)
                if isinstance(small.names, cst.ImportStar):
                    uncertainties.append(
                        Uncertainty(
                            kind="import_star",
                            site=f"import_star:{mod}",
                            policy="trace_required",
                        )
                    )
                    continue
                names = small.names if isinstance(small.names, (tuple, list)) else ()
                # from . import hlp 导入的是子模块，全名用点连接而非冒号。
                submodule_import = bool(small.relative) and small.module is None
                for alias in names:
                    if not isinstance(alias, cst.ImportAlias):
                        continue
                    imported = cst.Module([]).code_for_node(alias.name).strip()
                    if base is None:
                        uncertainties.append(
                            Uncertainty(kind="unresolved", site=f"import:{mod}:{imported}")
                        )
                        continue
                    key = bound_name(alias)
                    result[key] = f"{base}.{imported}" if submodule_import else f"{base}:{imported}"
            elif isinstance(small, cst.Import):
                names = small.names if isinstance(small.names, (tuple, list)) else ()
                for alias in names:
                    if not isinstance(alias, cst.ImportAlias):
                        continue
                    dotted = cst.Module([]).code_for_node(alias.name).strip()
                    result[bound_name(alias)] = dotted if alias.asname else dotted.split(".")[0]
    return result, tuple(uncertainties)


def generate_manifest(repo: Path, base: str, head: str, *, owner: str = "") -> PatchManifest:
    """从 commit 范围生成补丁清单。"""
    logger.info("生成补丁清单：范围=%s..%s owner=%s", base, head, owner)
    if base == head:
        raise ValueError("base 与 head 不能相同：补丁范围为空")
    missing = [rev for rev in (base, head) if not rev_exists(repo, rev)]
    if missing:
        raise ValueError(f"revision 不存在：{', '.join(missing)}")
    try:
        all_files = changed_files(repo, base, head)
    except subprocess.CalledProcessError as exc:
        raise ValueError(f"读取 {base}..{head} 的改动文件失败：{exc}") from exc

    units: list[SymbolUnit] = []
    externals: list[ExternalRef] = []
    renames: list[SymbolRename] = []
    uncertainties: list[Uncertainty] = []

    # 缓存 git blob 与 CST 解析结果：同一源码在多处复用，避免重复子进程与重复解析。
    blob_cache: dict[tuple[str, str], str | None] = {}
    module_cache: dict[str, cst.Module] = {}
    deps_cache: dict[str, tuple[dict[str, tuple[str, ...]], tuple[Uncertainty, ...]]] = {}

    def load_blob(rev: str, path: str) -> str | None:
        key = (rev, path)
        if key not in blob_cache:
            blob_cache[key] = read_blob(repo, rev, path)
        return blob_cache[key]

    def parse(source: str) -> cst.Module:
        parsed = module_cache.get(source)
        if parsed is None:
            parsed = cst.parse_module(source)
            module_cache[source] = parsed
        return parsed

    def dependencies(source: str) -> tuple[dict[str, tuple[str, ...]], tuple[Uncertainty, ...]]:
        cached = deps_cache.get(source)
        if cached is None:
            cached = analyze_dependencies(source)
            deps_cache[source] = cached
        return cached

    # 项目顶层包名：从改动文件路径推断，再并入当前文件的模块根，
    # 使同包内未改动的模块也算项目内部依赖。
    project_roots: set[str] = set()
    for cf in all_files:
        if is_source(cf.path):
            mod = module_name(cf.path)
            if mod:
                project_roots.add(mod.split(".")[0])

    for cf in all_files:
        if not is_source(cf.path):
            continue
        base_path = cf.base_path
        if base_path is None or not is_source(base_path):
            continue
        base_src = load_blob(base, base_path)
        head_src = load_blob(head, cf.path)
        if base_src is None or head_src is None:
            continue

        mod = module_name(cf.path)
        if not mod:
            continue
        is_package = cf.path.replace("\\", "/").endswith("__init__.py")
        package = mod if is_package else mod.rpartition(".")[0]
        internal_roots = project_roots | {mod.split(".")[0]}

        base_defs = _symbols(base_src, parse(base_src))
        head_defs = _symbols(head_src, parse(head_src))
        edges, uncs = dependencies(head_src)
        uncertainties.extend(uncs)
        imported, import_uncs = _imported_symbols(head_src, mod, package, parse(head_src))
        uncertainties.extend(import_uncs)

        for name, definitions in head_defs.items():
            earlier = base_defs.get(name)
            if not earlier:
                continue  # 只在基线已有定义上生成补丁单元
            changed = _changed_definition(earlier, definitions)
            if changed is None:
                continue
            node, old_code, new_code = changed

            # 依赖传递闭包（同模块内一律按值部署，过近似安全）。
            closure = transitive_closure(edges, (name,))
            deps: list[Dep] = [Dep(n, "by_value") for n in closure if n != name]
            # 函数体用到的 import 名字作为 by-reference 依赖。
            try:
                fn_tree = ast.parse(textwrap.dedent(new_code))
                # 只收集真正被调用的 import 名字。注解里的类型名不求值，
                # 不作为运行时依赖。
                body_names = {
                    n.func.id
                    for stmt in fn_tree.body
                    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
                    for n in ast.walk(stmt)
                    if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                }
            except SyntaxError:
                body_names = set()
            for imported_name in sorted(body_names & set(imported)):
                if imported_name not in {d.name for d in deps}:
                    source_path = imported[imported_name]
                    deps.append(Dep(imported_name, "by_reference", source_path))
                    ext_mod, _sep, ext_attr = source_path.partition(":")
                    # 标准库/第三方依赖由目标环境提供，不校验源码 hash。
                    if ext_mod.split(".")[0] not in internal_roots:
                        continue
                    rel = f"{ext_mod.replace('.', '/')}.py"
                    ext_src = load_blob(base, f"src/{rel}") or load_blob(base, rel)
                    ext_hash = ""
                    if ext_src is not None:
                        ext_defs = _symbols(ext_src, parse(ext_src)).get(ext_attr, ())
                        if ext_defs:
                            ext_hash = canonical_hash(_definition_code(ext_defs[0]))
                    externals.append(
                        ExternalRef(
                            external_id=source_path,
                            module=ext_mod,
                            qualname=ext_attr,
                            expect_hash=ext_hash,
                        )
                    )
            payload = _payload_code(node)
            decoration = tuple(cst.Module([]).code_for_node(d) for d in node.node.decorators)
            span = canonical_hash(old_code)  # 定义 span 用基线源码指纹稳定表达
            symbol_id = make_symbol_id(mod, name, span, canonical_hash(old_code))
            locator = TargetLocator(
                module=mod,
                path=tuple(name.split(".")),
                descriptor_kind=node.descriptor_kind,  # type: ignore[arg-type]
            )
            units.append(
                SymbolUnit(
                    symbol_id=symbol_id,
                    kind=node.symbol_kind,  # type: ignore[arg-type]
                    name=name,
                    qualname=name,
                    module=mod,
                    locator=locator,
                    payload=payload,
                    decoration=decoration,
                    deps=tuple(deps),
                    expect_base_hash=canonical_hash(old_code),
                    replacement_hash=canonical_hash(payload),
                )
            )

    # 去重 uncertainties
    seen_unc: set[tuple[str, str]] = set()
    unique_uncs: list[Uncertainty] = []
    for u in uncertainties:
        key = (u.kind, u.site)
        if key not in seen_unc:
            seen_unc.add(key)
            unique_uncs.append(u)

    # 已是部署单元的符号不再作为外部依赖：同一符号不能既按值又按引用部署。
    unit_targets = {f"{u.module}:{u.qualname}" for u in units}
    seen_ext: set[str] = set()
    unique_exts: list[ExternalRef] = []
    for ext in externals:
        if ext.external_id in unit_targets or ext.external_id in seen_ext:
            continue
        seen_ext.add(ext.external_id)
        unique_exts.append(ext)

    logger.info(
        "补丁清单生成完成：单元=%d 外部引用=%d 不确定性=%d",
        len(units),
        len(unique_exts),
        len(unique_uncs),
    )
    return PatchManifest(
        base_commit=base,
        head_commit=head,
        owner=owner,
        units=tuple(units),
        externals=tuple(unique_exts),
        renames=tuple(renames),
        uncertainties=tuple(unique_uncs),
        metadata={"source": "commit-gen", "repo": str(repo)},
    )
