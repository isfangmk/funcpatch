"""源码定义提取：把模块源码解析成「属性路径 + 种类 → 无损源码」的映射。

清单生成（读 git blob）与手动声明（读插件源码）共用这一层：用 LibCST 取出
定义的原始文本（装饰器、注释、格式都保留），再交给指纹与依赖分析。
"""

from __future__ import annotations

import textwrap

import libcst as cst

FUNCTION = "function"
CLASSMETHOD = "classmethod"
STATICMETHOD = "staticmethod"
PROPERTY_GET = "property_get"
PROPERTY_SET = "property_set"
PROPERTY_DELETE = "property_delete"
CLASS = "class"
VALUE = "value"

PROPERTY_KINDS = frozenset({PROPERTY_GET, PROPERTY_SET, PROPERTY_DELETE})


class Definition:
    """一处定义：属性路径、种类、去缩进的无损源码。"""

    __slots__ = ("path", "kind", "code")

    def __init__(self, path: str, kind: str, code: str) -> None:
        self.path = path
        self.kind = kind
        self.code = code

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"Definition({self.path!r}, {self.kind!r})"


def _code(node: cst.CSTNode) -> str:
    """节点 -> 源码文本；统一去掉公共缩进，保证拼接后可直接 exec。"""
    return textwrap.dedent(cst.Module([]).code_for_node(node)).strip("\n") + "\n"


def _decorator_head(decorator: cst.Decorator) -> str:
    """装饰器的裸名字，如 "property" / "theme.setter" / "patch"。"""
    text = cst.Module([]).code_for_node(decorator).strip().lstrip("@").strip()
    return text.split("(", 1)[0].strip()


def _heads(node: cst.FunctionDef) -> tuple[str, ...]:
    return tuple(_decorator_head(d) for d in node.decorators)


def _function_kind(heads: tuple[str, ...]) -> str:
    for head in heads:
        if head == "property":
            return PROPERTY_GET
        if head.endswith(".setter"):
            return PROPERTY_SET
        if head.endswith(".deleter"):
            return PROPERTY_DELETE
        if head == "classmethod":
            return CLASSMETHOD
        if head == "staticmethod":
            return STATICMETHOD
    return FUNCTION


def _is_property_decorator(head: str) -> bool:
    return head == "property" or head.endswith((".setter", ".deleter"))


def _is_patch_decorator(head: str) -> bool:
    return head in ("patch", "funcpatch.patch")


def _without_decorators(node: cst.FunctionDef, drop) -> cst.FunctionDef:
    kept = [d for d in node.decorators if not drop(_decorator_head(d))]
    return node.with_changes(decorators=kept)


def _assigned_name(stmt: cst.CSTNode) -> tuple[str, cst.CSTNode] | None:
    """简单赋值 NAME = ... / NAME: T = ... 返回 (名字, 语句)；其它形式返回 None。"""
    if not isinstance(stmt, cst.SimpleStatementLine) or len(stmt.body) != 1:
        return None
    small = stmt.body[0]
    if isinstance(small, cst.Assign) and len(small.targets) == 1:
        target = small.targets[0].target
        if isinstance(target, cst.Name):
            return target.value, small
    if isinstance(small, cst.AnnAssign) and small.value is not None:
        if isinstance(small.target, cst.Name):
            return small.target.value, small
    return None


def _collect(body, prefix: str, found: dict[tuple[str, str], Definition]) -> None:
    for stmt in body:
        if isinstance(stmt, cst.FunctionDef):
            path = f"{prefix}{stmt.name.value}"
            kind = _function_kind(_heads(stmt))
            # 同名定义（overload 桩、条件分支）以最后出现者为准。
            found[(path, kind)] = Definition(path, kind, _code(stmt))
        elif isinstance(stmt, cst.ClassDef):
            path = f"{prefix}{stmt.name.value}"
            if not prefix:
                found[(path, CLASS)] = Definition(path, CLASS, _code(stmt))
            _collect(getattr(stmt.body, "body", ()), f"{path}.", found)
        else:
            assigned = _assigned_name(stmt)
            if assigned is not None:
                name, node = assigned
                path = f"{prefix}{name}"
                found[(path, VALUE)] = Definition(path, VALUE, _code(node))


def definitions(source: str) -> dict[tuple[str, str], Definition]:
    """模块源码 → {(属性路径, 种类): Definition}。

    覆盖模块级函数、类、简单赋值，以及类内的方法与类属性；
    property 的 getter/setter/deleter 按种类分开存放。
    """
    found: dict[tuple[str, str], Definition] = {}
    _collect(cst.parse_module(source).body, "", found)
    return found


def strip_patch_decorators(source: str) -> str:
    """去掉模块源码里的 @patch 装饰器。

    声明式插件的依赖分析用：@patch 只在生成清单时有意义，替代实现本身不依赖它。
    """
    module = cst.parse_module(source)

    class Stripper(cst.CSTTransformer):
        def leave_FunctionDef(
            self, original_node: cst.FunctionDef, updated_node: cst.FunctionDef
        ) -> cst.FunctionDef:
            return _without_decorators(updated_node, _is_patch_decorator)

    return module.visit(Stripper()).code


def _top_function(source: str) -> cst.FunctionDef | None:
    for stmt in cst.parse_module(textwrap.dedent(source)).body:
        if isinstance(stmt, cst.FunctionDef):
            return stmt
    return None


def payload_of(code: str, kind: str) -> str:
    """把定义源码整理成可独立 exec 的实现。

    property 的 @property / @x.setter / @x.deleter 依赖外层 property 名字，
    独立执行会 NameError；统一剥掉，由部署层装回 property 的对应部分。
    """
    if kind not in PROPERTY_KINDS:
        return code
    node = _top_function(code)
    if node is None:
        return code
    return _code(_without_decorators(node, _is_property_decorator))


def declaration_payload(source: str, kind: str | None, *, name: str) -> tuple[str, str]:
    """整理 @patch 声明的函数源码，返回 (payload, 种类)。

    剥掉 funcpatch 自己的 @patch 装饰器——它只在插件模块里有意义；函数改名为
    目标属性名，声明处的名字不必与目标一致。kind 为 None 时从剩余装饰器推断。
    """
    node = _top_function(source)
    if node is None:
        raise ValueError("替代实现必须是模块顶层的 def / async def")
    cleaned = _without_decorators(node, _is_patch_decorator)
    resolved = kind or _function_kind(_heads(cleaned))
    if resolved in PROPERTY_KINDS:
        cleaned = _without_decorators(cleaned, _is_property_decorator)
    return _code(cleaned.with_changes(name=cst.Name(name))), resolved
