"""基于 LibCST 的无损定义提取与装饰器清理。"""

from __future__ import annotations

import textwrap
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import libcst as cst


@dataclass(frozen=True)
class Definition:
    """模块里的一个可定位定义。"""

    path: str
    kind: str
    code: str


def _clean_code(code: str) -> str:
    text = textwrap.dedent(code).strip("\n")
    lines = text.splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines) + "\n"


def _code_of(node: cst.CSTNode) -> str:
    return cst.Module([]).code_for_node(node)


def _decorator_parts(node: cst.BaseExpression) -> list[str]:
    """把装饰器表达式还原为点分名字链，忽略调用参数。"""
    if isinstance(node, cst.Name):
        return [node.value]
    if isinstance(node, cst.Attribute):
        return [*_decorator_parts(node.value), node.attr.value]
    if isinstance(node, cst.Call):
        return _decorator_parts(node.func)
    return []


def _decorator_leaf(node: cst.BaseExpression) -> str:
    parts = _decorator_parts(node)
    return parts[-1] if parts else ""


def _function_kind(node: cst.FunctionDef) -> str:
    names = [_decorator_leaf(decorator.decorator) for decorator in node.decorators]
    if "setter" in names:
        return "property_set"
    if "deleter" in names:
        return "property_delete"
    if "property" in names:
        return "property_get"
    if "classmethod" in names:
        return "classmethod"
    if "staticmethod" in names:
        return "staticmethod"
    return "function"


def _target_names(target: cst.CSTNode) -> list[str]:
    """递归收集赋值目标里的名字，覆盖元组、列表与星号解包。"""
    if isinstance(target, cst.Name):
        return [target.value]
    if isinstance(target, (cst.Tuple, cst.List)):
        names: list[str] = []
        for element in target.elements:
            if isinstance(element, cst.Element):
                names.extend(_target_names(element.value))
            elif isinstance(element, cst.StarredElement):
                names.extend(_target_names(element.value))
        return names
    return []


def _assignment_names(node: cst.Assign | cst.AnnAssign) -> list[str]:
    targets: list[cst.CSTNode] = []
    if isinstance(node, cst.Assign):
        targets = [target.target for target in node.targets]
    else:
        targets = [node.target]
    names: list[str] = []
    for target in targets:
        names.extend(_target_names(target))
    return names


def _collect(
    body: cst.BaseSuite | Sequence[cst.CSTNode],
    prefix: str,
    table: dict[tuple[str, str], Definition],
) -> None:
    statements: Sequence[cst.CSTNode] = body.body if isinstance(body, cst.BaseSuite) else body
    for statement in statements:
        if isinstance(statement, cst.SimpleStatementLine):
            _collect(statement.body, prefix, table)
            continue
        if isinstance(statement, (cst.FunctionDef,)):
            path = f"{prefix}.{statement.name.value}" if prefix else statement.name.value
            kind = _function_kind(statement)
            key = (path, kind)
            if key not in table:
                table[key] = Definition(path=path, kind=kind, code=_clean_code(_code_of(statement)))
            continue
        if isinstance(statement, cst.ClassDef):
            path = f"{prefix}.{statement.name.value}" if prefix else statement.name.value
            key = (path, "class")
            if key not in table:
                table[key] = Definition(
                    path=path, kind="class", code=_clean_code(_code_of(statement))
                )
            _collect(statement.body, path, table)
            continue
        if isinstance(statement, (cst.Assign, cst.AnnAssign)):
            for name in _assignment_names(statement):
                path = f"{prefix}.{name}" if prefix else name
                key = (path, "value")
                if key not in table:
                    table[key] = Definition(
                        path=path, kind="value", code=_clean_code(_code_of(statement))
                    )


def definitions(source: str) -> dict[tuple[str, str], Definition]:
    """提取模块中的定义表：(路径, 种类) -> Definition。"""
    try:
        module = cst.parse_module(source)
    except cst.ParserSyntaxError:
        return {}
    table: dict[tuple[str, str], Definition] = {}
    _collect(module.body, "", table)
    return table


class _DecoratorRemover(cst.CSTTransformer):
    def __init__(self, predicate) -> None:
        super().__init__()
        self._predicate = predicate

    def _filter(self, decorators: Sequence[cst.Decorator]) -> tuple[cst.Decorator, ...]:
        return tuple(item for item in decorators if not self._predicate(item.decorator))

    def leave_FunctionDef(
        self, original_node: cst.FunctionDef, updated_node: cst.FunctionDef
    ) -> cst.FunctionDef:
        return updated_node.with_changes(decorators=self._filter(updated_node.decorators))

    def leave_ClassDef(
        self, original_node: cst.ClassDef, updated_node: cst.ClassDef
    ) -> cst.ClassDef:
        return updated_node.with_changes(decorators=self._filter(updated_node.decorators))


def payload_of(code: str, kind: str) -> str:
    """去掉描述符装饰器，生成可直接 exec 的普通函数源码。"""
    module = cst.parse_module(code)
    descriptor_names = {
        "function": set(),
        "class": set(),
        "value": set(),
        "classmethod": {"classmethod"},
        "staticmethod": {"staticmethod"},
        "property_get": {"property"},
        "property_set": {"setter"},
        "property_delete": {"deleter"},
    }.get(kind, set())
    if not descriptor_names:
        return _clean_code(code)
    transformer = _DecoratorRemover(lambda dec: _decorator_leaf(dec) in descriptor_names)
    stripped = module.visit(transformer)
    return _clean_code(stripped.code)


def _is_funcpatch_patch(decorator: cst.BaseExpression, imports: Mapping[str, str]) -> bool:
    """依据导入绑定判断装饰器是否指向 funcpatch.patch，避免误删同名装饰器。"""
    parts = _decorator_parts(decorator)
    if not parts:
        return False
    spec = imports.get(parts[0])
    if spec is None:
        return False
    if ":" in spec:
        module_name, _, attr = spec.partition(":")
        return module_name == "funcpatch" and attr == "patch" and len(parts) == 1
    return ".".join([spec, *parts[1:]]) == "funcpatch.patch"


def strip_patch_decorators(source: str, imports: Mapping[str, str]) -> str:
    """按导入绑定去掉 funcpatch.patch 装饰器，保留其它装饰器与模块内容。"""
    module = cst.parse_module(textwrap.dedent(source))
    transformer = _DecoratorRemover(lambda dec: _is_funcpatch_patch(dec, imports))
    stripped = module.visit(transformer)
    return stripped.code
