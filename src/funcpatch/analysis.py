"""静态依赖分析：每个定义引用了哪些自身作用域之外的名字与属性链。

分析只读源码，不执行目标代码。原则是过近似：漏一个引用会让补丁跑在错误的
假设上，多带一个引用只是多校验一个名字。判断不了的动态引用记为 Uncertainty，
不静默丢弃。

「作用域之外」以定义自身为界：模块级名字对函数来说也是外部引用——它要么由
宿主模块提供（按引用校验），要么随单元一起部署。
"""

from __future__ import annotations

import ast
import builtins
import textwrap
from collections.abc import Sequence
from dataclasses import dataclass, field

from .sources import CLASS, definitions

# 运行时由宿主模块或 funcpatch 提供的名字，不算依赖
INJECTED = frozenset(
    {
        "__name__",
        "__file__",
        "__doc__",
        "__package__",
        "__spec__",
        "__loader__",
        "__funcpatch_original__",
        "self",
        "cls",
    }
)

_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


@dataclass(frozen=True)
class Uncertainty:
    """静态分析盲区。"""

    kind: str  # getattr / eval / exec / dynamic_import / import_star / unresolved
    site: str
    policy: str = "note"  # note：仅记录；reject：清单校验不通过


@dataclass
class Analysis:
    """一个模块的分析结果，键都是定义的属性路径。"""

    # 路径 -> 作用域外的自由名
    free: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # 绑定名 -> 导入来源（"module:attr" 或 "module"）
    imports: dict[str, str] = field(default_factory=dict)
    # 路径 -> 以自由名为根的属性链，形如 "helpers.compute" / "Settings.build"
    chains: dict[str, tuple[str, ...]] = field(default_factory=dict)
    uncertainties: tuple[Uncertainty, ...] = ()


def is_builtin(name: str) -> bool:
    return hasattr(builtins, name)


def _params(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> set[str]:
    args = node.args
    names = {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
    for extra in (args.vararg, args.kwarg):
        if extra is not None:
            names.add(extra.arg)
    return names


def _target_names(target: ast.AST) -> set[str]:
    """赋值目标里的名字（解包、星号、嵌套）。"""
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, ast.Starred):
        return _target_names(target.value)
    if isinstance(target, (ast.Tuple, ast.List)):
        return set().union(*(_target_names(e) for e in target.elts)) if target.elts else set()
    return set()


def _direct_stores(nodes: Sequence[ast.AST]) -> set[str]:
    """当前作用域内直接绑定的名字；不进入嵌套函数、lambda、类体与推导式的内部。

    global / nonlocal 声明的名字不算绑定：它们指向外层作用域，是外部引用。
    """
    bound: set[str] = set()
    declared_global: set[str] = set()

    def visit(node: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            bound.add(node.name)
            return
        if isinstance(node, ast.Lambda):
            return
        if isinstance(node, ast.ClassDef):
            bound.add(node.name)
            return
        if isinstance(node, _COMPREHENSIONS):
            return
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bound.add(node.id)
        elif isinstance(node, ast.alias):
            bound.add(node.asname or node.name.split(".")[0])
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            bound.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            bound.add(node.rest)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            declared_global.update(node.names)
        for child in ast.iter_child_nodes(node):
            visit(child)

    for node in nodes:
        visit(node)
    return bound - declared_global


def _prelude(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> list[ast.AST]:
    """定义时在外层作用域求值的部分：装饰器、默认值、注解。"""
    args = node.args
    prelude: list[ast.AST] = [*args.defaults]
    prelude += [d for d in args.kw_defaults if d is not None]
    prelude += [*args.posonlyargs, *args.args, *args.kwonlyargs]
    if args.vararg is not None:
        prelude.append(args.vararg)
    if args.kwarg is not None:
        prelude.append(args.kwarg)
    if isinstance(node, ast.Lambda):
        return prelude
    prelude = [*node.decorator_list, *prelude]
    if node.returns is not None:
        prelude.append(node.returns)
    return prelude


def _dotted(node: ast.AST) -> tuple[str, str] | None:
    """属性链 -> (根名, "a.b.c")；根不是名字时返回 None。"""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        return node.id, ".".join(reversed(parts))
    return None


class _Scope:
    """收集一个定义里的自由名与属性链。

    不在 bound 里的名字就是外部引用：读取如此，对 global / nonlocal 声明的名字
    写入也如此（它们在当前作用域没有被绑定）。
    """

    def __init__(self) -> None:
        self.free: set[str] = set()
        self.chains: set[str] = set()

    def walk(self, node: ast.AST, bound: set[str]) -> None:
        if isinstance(node, ast.Name):
            if node.id not in bound:
                self.free.add(node.id)
            return
        if isinstance(node, ast.Attribute):
            dotted = _dotted(node)
            if dotted is not None:
                if dotted[0] not in bound:
                    # 根名本身要绑定（可能是导入的模块或宿主模块的类），链用于定位符号。
                    self.free.add(dotted[0])
                    self.chains.add(f"{dotted[0]}.{dotted[1]}")
                return
            # 根不是名字（如 get_client().config）：继续走子节点
        elif isinstance(node, ast.Lambda):
            for expr in _prelude(node):
                self.walk(expr, bound)
            # lambda 的 body 是单个表达式，不是语句列表。
            self.walk(node.body, bound | _params(node))
            return
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for expr in _prelude(node):
                self.walk(expr, bound)
            inner = bound | _params(node) | _direct_stores(node.body)
            for stmt in node.body:
                self.walk(stmt, inner)
            return
        elif isinstance(node, ast.ClassDef):
            for expr in (*node.decorator_list, *node.bases, *node.keywords):
                self.walk(expr, bound)
            self.walk_class_body(node.body, bound)
            return
        elif isinstance(node, _COMPREHENSIONS):
            self._walk_comprehension(node, bound)
            return
        for child in ast.iter_child_nodes(node):
            self.walk(child, bound)

    def _walk_comprehension(self, node: ast.AST, bound: set[str]) -> None:
        """推导式有独立作用域：第一个可迭代对象在外层求值，其余在内层。"""
        inner = set(bound)
        for index, generator in enumerate(node.generators):  # type: ignore[attr-defined]
            self.walk(generator.iter, bound if index == 0 else inner)
            inner |= _target_names(generator.target)
            for condition in generator.ifs:
                self.walk(condition, inner)
        if isinstance(node, ast.DictComp):
            self.walk(node.key, inner)
            self.walk(node.value, inner)
        else:
            self.walk(node.elt, inner)  # type: ignore[attr-defined]

    def walk_class_body(self, body: Sequence[ast.stmt], outer: set[str]) -> None:
        """类体：非函数语句按类作用域解析；方法体看不到类作用域的名字。"""
        class_bound = outer | _direct_stores(body)
        for stmt in body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for expr in _prelude(stmt):
                    self.walk(expr, class_bound)
                inner = outer | _params(stmt) | _direct_stores(stmt.body)
                for inner_stmt in stmt.body:
                    self.walk(inner_stmt, inner)
            else:
                self.walk(stmt, class_bound)


def _module_level_statements(body: Sequence[ast.stmt]) -> list[ast.stmt]:
    """展开模块级的 try / if / with / for 体，收集其中的 import 语句。

    `try: import x except ImportError: ...` 是可选依赖的常见写法，import 同样
    在模块级生效，不能漏掉。
    """
    found: list[ast.stmt] = []
    for stmt in body:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            found.append(stmt)
        elif isinstance(stmt, ast.Try):
            found.extend(_module_level_statements(stmt.body))
            for handler in stmt.handlers:
                found.extend(_module_level_statements(handler.body))
            found.extend(_module_level_statements(stmt.orelse))
            found.extend(_module_level_statements(stmt.finalbody))
        elif isinstance(stmt, ast.If):
            found.extend(_module_level_statements(stmt.body))
            found.extend(_module_level_statements(stmt.orelse))
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            found.extend(_module_level_statements(stmt.body))
        elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
            found.extend(_module_level_statements(stmt.body))
            found.extend(_module_level_statements(stmt.orelse))
    return found


def module_imports(tree: ast.Module, package: str) -> tuple[dict[str, str], list[Uncertainty]]:
    """模块级 import：绑定名 -> 来源；import * 记为盲区。"""
    result: dict[str, str] = {}
    uncertainties: list[Uncertainty] = []
    for stmt in _module_level_statements(tree.body):
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                result[alias.asname or alias.name.split(".")[0]] = (
                    alias.name if alias.asname else alias.name.split(".")[0]
                )
        elif isinstance(stmt, ast.ImportFrom):
            if any(alias.name == "*" for alias in stmt.names):
                uncertainties.append(Uncertainty("import_star", "import *"))
                continue
            base = stmt.module or ""
            if stmt.level:
                parts = package.split(".") if package else []
                up = stmt.level - 1
                if up > len(parts):
                    continue
                base = ".".join([*parts[: len(parts) - up], base]).rstrip(".")
            for alias in stmt.names:
                if not base:
                    result[alias.asname or alias.name] = alias.name
                elif stmt.module is None:
                    # from . import tools：导入的是子模块，不是包里的符号
                    result[alias.asname or alias.name] = f"{base}.{alias.name}"
                else:
                    result[alias.asname or alias.name] = f"{base}:{alias.name}"
    return result, uncertainties


def _dynamic_calls(code: str, path: str) -> list[Uncertainty]:
    found: list[Uncertainty] = []
    try:
        parsed = ast.parse(code)
    except SyntaxError:
        return found
    for node in ast.walk(parsed):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            continue
        name = node.func.id
        if name in ("getattr", "eval", "exec", "__import__"):
            found.append(Uncertainty("dynamic_import" if name == "__import__" else name, path))
    return found


def _scope_of(parsed: ast.Module, kind: str) -> _Scope:
    scope = _Scope()
    if kind == CLASS:
        for node in parsed.body:
            if isinstance(node, ast.ClassDef):
                for expr in (*node.decorator_list, *node.bases, *node.keywords):
                    scope.walk(expr, set())
                scope.walk_class_body(node.body, set())
        return scope
    first = parsed.body[0] if parsed.body else None
    if isinstance(first, (ast.FunctionDef, ast.AsyncFunctionDef)):
        # 装饰器、默认值、注解在定义处求值：宿主模块的名字对它们也是外部引用。
        for expr in _prelude(first):
            scope.walk(expr, set())
        inner = _params(first) | _direct_stores(first.body)
        for stmt in first.body:
            scope.walk(stmt, inner)
    else:
        # 简单赋值：被赋值的名字是定义本身，其余名字是外部引用。
        bound = _direct_stores(parsed.body)
        for stmt in parsed.body:
            scope.walk(stmt, bound)
    return scope


def analyze(source: str, package: str = "") -> Analysis:
    """分析一个模块的源码。package 是模块所属包，用于折算相对 import。"""
    tree = ast.parse(source)
    imports, uncertainties = module_imports(tree, package)

    free: dict[str, tuple[str, ...]] = {}
    chains: dict[str, tuple[str, ...]] = {}
    for (path, kind), definition in definitions(source).items():
        code = textwrap.dedent(definition.code)
        try:
            parsed = ast.parse(code)
        except SyntaxError:
            continue
        scope = _scope_of(parsed, kind)
        free[path] = tuple(sorted(scope.free - INJECTED))
        if scope.chains:
            chains[path] = tuple(sorted(scope.chains))
        uncertainties.extend(_dynamic_calls(code, path))
    return Analysis(free=free, imports=imports, chains=chains, uncertainties=tuple(uncertainties))
