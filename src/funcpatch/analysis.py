"""静态分析模块源码：自由名、导入来源、属性链与盲区。

分析只读取 AST，不执行目标代码。作用域按 Python 语义区分函数、lambda、
推导式与类体；名字解析取过近似，静态锚定不了的动态引用显式记录为盲区。
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from typing import Any

from .manifest import Uncertainty

DYNAMIC_CALLS = {
    "getattr": "getattr",
    "eval": "eval",
    "exec": "exec",
    "__import__": "dynamic_import",
}


def _is_try_star(node: ast.AST) -> bool:
    """Python 3.10 没有 ast.TryStar，3.11 起才存在该语法节点。"""
    try_star = getattr(ast, "TryStar", None)
    return isinstance(node, try_star) if isinstance(try_star, type) else False


def _pattern_bindings(pattern: ast.AST) -> set[str]:
    """收集 match 模式在当前作用域绑定的局部名。"""
    names: set[str] = set()
    if isinstance(pattern, ast.MatchAs):
        if pattern.name and pattern.name != "_":
            names.add(pattern.name)
        if pattern.pattern is not None:
            names.update(_pattern_bindings(pattern.pattern))
    elif isinstance(pattern, ast.MatchStar):
        if pattern.name and pattern.name != "_":
            names.add(pattern.name)
    elif isinstance(pattern, ast.MatchMapping):
        if pattern.rest and pattern.rest != "_":
            names.add(pattern.rest)
        for sub_pattern in pattern.patterns:
            names.update(_pattern_bindings(sub_pattern))
    elif isinstance(pattern, (ast.MatchSequence, ast.MatchOr)):
        for sub_pattern in pattern.patterns:
            names.update(_pattern_bindings(sub_pattern))
    elif isinstance(pattern, ast.MatchClass):
        for sub_pattern in [*pattern.patterns, *pattern.kwd_patterns]:
            names.update(_pattern_bindings(sub_pattern))
    return names


@dataclass
class Analysis:
    """单份源码的静态分析结果。"""

    free: dict[str, list[str]] = field(default_factory=dict)
    imports: dict[str, str] = field(default_factory=dict)
    chains: dict[str, list[str]] = field(default_factory=dict)
    uncertainties: tuple[Uncertainty, ...] = ()


class _Scope:
    __slots__ = ("bindings", "globals", "nonlocals")

    def __init__(
        self,
        bindings: set[str] | None = None,
        globals_: set[str] | None = None,
        nonlocals: set[str] | None = None,
    ) -> None:
        self.bindings = bindings or set()
        self.globals = globals_ or set()
        self.nonlocals = nonlocals or set()


def _target_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    if isinstance(node, ast.Name):
        names.add(node.id)
    elif isinstance(node, (ast.Tuple, ast.List)):
        for element in node.elts:
            names.update(_target_names(element))
    elif isinstance(node, ast.Starred):
        names.update(_target_names(node.value))
    return names


def _argument_names(args: ast.arguments) -> set[str]:
    names = {arg.arg for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]}
    if args.vararg:
        names.add(args.vararg.arg)
    if args.kwarg:
        names.add(args.kwarg.arg)
    return names


def _collect_scope(stmts: list[ast.stmt]) -> _Scope:
    """收集一个函数/类作用域内的绑定名与 global/nonlocal 声明。"""
    bindings: set[str] = set()
    globals_: set[str] = set()
    nonlocals: set[str] = set()

    def visit(node: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            bindings.add(node.name)
            return
        if isinstance(node, ast.ClassDef):
            bindings.add(node.name)
            return
        if isinstance(node, ast.Lambda):
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            return
        if isinstance(node, ast.Match):
            visit(node.subject)
            for case in node.cases:
                bindings.update(_pattern_bindings(case.pattern))
                if case.guard is not None:
                    visit(case.guard)
                for stmt in case.body:
                    visit(stmt)
            return
        if isinstance(node, ast.Global):
            globals_.update(node.names)
            bindings.difference_update(node.names)
            return
        if isinstance(node, ast.Nonlocal):
            nonlocals.update(node.names)
            bindings.difference_update(node.names)
            return
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name != "*":
                    bindings.add(alias.asname or alias.name.split(".")[0])
            return
        if isinstance(node, ast.Assign):
            for target in node.targets:
                bindings.update(_target_names(target))
        elif isinstance(node, ast.AnnAssign):
            bindings.update(_target_names(node.target))
        elif isinstance(node, ast.AugAssign):
            bindings.update(_target_names(node.target))
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            bindings.update(_target_names(node.target))
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    bindings.update(_target_names(item.optional_vars))
        elif isinstance(node, ast.ExceptHandler):
            if node.name:
                bindings.add(node.name)
        elif isinstance(node, ast.NamedExpr):
            bindings.update(_target_names(node.target))
        for child in ast.iter_child_nodes(node):
            visit(child)

    for stmt in stmts:
        visit(stmt)
    bindings.difference_update(globals_)
    bindings.difference_update(nonlocals)
    return _Scope(bindings, globals_, nonlocals)


def _resolve_relative(module: str | None, level: int, package: str) -> str:
    if level == 0:
        return module or ""
    if not package:
        return module or ""
    parts = package.split(".")
    if level > 1:
        drop = level - 1
        parts = parts[:-drop] if drop < len(parts) else []
    if module:
        parts = [*parts, *module.split(".")]
    return ".".join(parts)


def _attribute_chain(node: ast.Attribute) -> tuple[str, list[str]] | None:
    parts = [node.attr]
    current: ast.AST = node.value
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
        parts.reverse()
        return current.id, parts
    return None


class _ModuleAnalyzer:
    def __init__(self, source: str, package: str) -> None:
        self.tree = ast.parse(source)
        self.package = package
        self.imports: dict[str, str] = {}
        self.free_table: dict[str, set[str]] = {}
        self.chains_table: dict[str, set[str]] = {}
        self.uncertainties: list[Uncertainty] = []
        self._uncertainty_keys: set[tuple[str, str]] = set()

    # ---- 顶层分析 ----

    def run(self) -> Analysis:
        self._collect_imports(self.tree.body)
        for stmt in self.tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                free, chains = self._analyze_function(stmt, stmt.name, outer_scopes=[])
                self._merge_entry(stmt.name, free, chains)
            elif isinstance(stmt, ast.ClassDef):
                self._analyze_class(stmt, stmt.name)
        analysis = Analysis(
            free={key: sorted(value) for key, value in self.free_table.items()},
            imports=dict(self.imports),
            chains={key: sorted(value) for key, value in self.chains_table.items() if value},
            uncertainties=tuple(self.uncertainties),
        )
        return analysis

    def _merge_entry(self, path: str, free: set[str], chains: set[str]) -> None:
        self.free_table.setdefault(path, set()).update(free)
        if chains:
            self.chains_table.setdefault(path, set()).update(chains)

    # ---- 导入收集 ----

    def _collect_imports(self, stmts: list[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    bound = alias.asname or alias.name.split(".")[0]
                    target = alias.name if alias.asname else bound
                    self.imports[bound] = target
            elif isinstance(stmt, ast.ImportFrom):
                base = _resolve_relative(stmt.module, stmt.level, self.package)
                for alias in stmt.names:
                    if alias.name == "*":
                        self._record_uncertainty("import_star", "import *")
                        continue
                    bound = alias.asname or alias.name
                    if stmt.module is None:
                        target = f"{base}.{alias.name}" if base else alias.name
                    else:
                        target = f"{base}:{alias.name}" if base else alias.name
                    self.imports[bound] = target
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            elif isinstance(stmt, ast.If):
                self._collect_imports(stmt.body)
                self._collect_imports(stmt.orelse)
            elif isinstance(stmt, ast.Try) or _is_try_star(stmt):
                node: Any = stmt
                self._collect_imports(node.body)
                for handler in node.handlers:
                    self._collect_imports(handler.body)
                self._collect_imports(node.orelse)
                self._collect_imports(node.finalbody)
            elif isinstance(stmt, ast.Match):
                for case in stmt.cases:
                    self._collect_imports(case.body)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                self._collect_imports(stmt.body)
            elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
                self._collect_imports(stmt.body)
                self._collect_imports(stmt.orelse)

    # ---- 名字解析 ----

    @staticmethod
    def _is_external(name: str, scopes: list[_Scope]) -> bool:
        for scope in scopes:
            if name in scope.globals:
                return True
            if name in scope.nonlocals:
                continue
            if name in scope.bindings:
                return False
        return True

    def _record_uncertainty(self, kind: str, site: str) -> None:
        key = (kind, site)
        if key not in self._uncertainty_keys:
            self._uncertainty_keys.add(key)
            self.uncertainties.append(Uncertainty(kind=kind, site=site))

    # ---- 函数分析 ----

    def _analyze_function(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        path: str,
        *,
        outer_scopes: list[_Scope],
    ) -> tuple[set[str], set[str]]:
        free: set[str] = set()
        chains: set[str] = set()
        site = path
        scope = _collect_scope(node.body)
        scope.bindings.update(_argument_names(node.args))

        # 装饰器、默认值、注解在定义处（外层作用域）求值
        for decorator in node.decorator_list:
            self._walk_expr(decorator, outer_scopes, free, chains, site)
        self._walk_arguments_outer(node.args, outer_scopes, free, chains, site)
        if node.returns is not None:
            self._walk_expr(node.returns, outer_scopes, free, chains, site)

        scopes = [scope, *outer_scopes]
        for stmt in node.body:
            self._walk_stmt(stmt, scopes, free, chains, site)
        return free, chains

    def _walk_arguments_outer(
        self,
        args: ast.arguments,
        scopes: list[_Scope],
        free: set[str],
        chains: set[str],
        site: str,
    ) -> None:
        for default in [*args.defaults, *(d for d in args.kw_defaults if d is not None)]:
            self._walk_expr(default, scopes, free, chains, site)
        for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
            if arg.annotation is not None:
                self._walk_expr(arg.annotation, scopes, free, chains, site)
        if args.vararg and args.vararg.annotation is not None:
            self._walk_expr(args.vararg.annotation, scopes, free, chains, site)
        if args.kwarg and args.kwarg.annotation is not None:
            self._walk_expr(args.kwarg.annotation, scopes, free, chains, site)

    def _analyze_class(self, node: ast.ClassDef, path: str) -> None:
        free: set[str] = set()
        chains: set[str] = set()
        for decorator in node.decorator_list:
            self._walk_expr(decorator, [], free, chains, path)
        for base in node.bases:
            self._walk_expr(base, [], free, chains, path)
        for keyword in node.keywords:
            self._walk_expr(keyword.value, [], free, chains, path)

        class_scope = _collect_scope(node.body)
        class_scopes = [class_scope]
        for stmt in node.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                member_path = f"{path}.{stmt.name}"
                member_free, member_chains = self._analyze_function(
                    stmt, member_path, outer_scopes=[]
                )
                self._merge_entry(member_path, member_free, member_chains)
                free.update(member_free)
                chains.update(member_chains)
            elif isinstance(stmt, ast.ClassDef):
                inner_path = f"{path}.{stmt.name}"
                self._analyze_class(stmt, inner_path)
                free.update(self.free_table.get(inner_path, set()))
            else:
                self._walk_stmt(stmt, class_scopes, free, chains, path)

        self._merge_entry(path, free, chains)

    # ---- 表达式遍历 ----

    def _walk_expr(
        self,
        node: ast.AST | None,
        scopes: list[_Scope],
        free: set[str],
        chains: set[str],
        site: str,
    ) -> None:
        if node is None:
            return
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load) and self._is_external(node.id, scopes):
                free.add(node.id)
            return
        if isinstance(node, ast.Attribute):
            chain = _attribute_chain(node)
            if chain is not None:
                root, parts = chain
                if self._is_external(root, scopes):
                    free.add(root)
                    chains.add(".".join(parts))
                return
            self._walk_expr(node.value, scopes, free, chains, site)
            return
        if isinstance(node, ast.Lambda):
            for default in [
                *node.args.defaults,
                *(d for d in node.args.kw_defaults if d is not None),
            ]:
                self._walk_expr(default, scopes, free, chains, site)
            lambda_scope = _Scope(_argument_names(node.args))
            self._walk_expr(node.body, [lambda_scope, *scopes], free, chains, site)
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            generators = node.generators
            if not generators:
                return
            self._walk_expr(generators[0].iter, scopes, free, chains, site)
            comp_bindings: set[str] = set()
            for generator in generators:
                comp_bindings.update(_target_names(generator.target))
            comp_scope = _Scope(comp_bindings)
            inner = [comp_scope, *scopes]
            for index, generator in enumerate(generators):
                if index > 0:
                    self._walk_expr(generator.iter, inner, free, chains, site)
                for condition in generator.ifs:
                    self._walk_expr(condition, inner, free, chains, site)
            if isinstance(node, ast.DictComp):
                self._walk_expr(node.key, inner, free, chains, site)
                self._walk_expr(node.value, inner, free, chains, site)
            else:
                self._walk_expr(node.elt, inner, free, chains, site)
            return
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                name = node.func.id
                if name in DYNAMIC_CALLS and self._is_external(name, scopes):
                    self._record_uncertainty(DYNAMIC_CALLS[name], site)
            self._walk_expr(node.func, scopes, free, chains, site)
            for arg in node.args:
                self._walk_expr(arg, scopes, free, chains, site)
            for keyword in node.keywords:
                self._walk_expr(keyword.value, scopes, free, chains, site)
            return
        if isinstance(node, ast.NamedExpr):
            self._walk_expr(node.value, scopes, free, chains, site)
            return
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr_context):
                continue
            if isinstance(child, ast.expr):
                self._walk_expr(child, scopes, free, chains, site)

    # ---- 语句遍历 ----

    def _walk_pattern(
        self,
        pattern: ast.AST,
        scopes: list[_Scope],
        free: set[str],
        chains: set[str],
        site: str,
    ) -> None:
        """遍历模式里的表达式读取；捕获名本身不是外部引用。"""
        if isinstance(pattern, ast.MatchValue):
            self._walk_expr(pattern.value, scopes, free, chains, site)
            return
        if isinstance(pattern, ast.MatchClass):
            self._walk_expr(pattern.cls, scopes, free, chains, site)
            for sub_pattern in [*pattern.patterns, *pattern.kwd_patterns]:
                self._walk_pattern(sub_pattern, scopes, free, chains, site)
            return
        if isinstance(pattern, ast.MatchMapping):
            for key in pattern.keys:
                self._walk_expr(key, scopes, free, chains, site)
            for sub_pattern in pattern.patterns:
                self._walk_pattern(sub_pattern, scopes, free, chains, site)
            return
        if isinstance(pattern, (ast.MatchSequence, ast.MatchOr)):
            for sub_pattern in pattern.patterns:
                self._walk_pattern(sub_pattern, scopes, free, chains, site)
            return
        if isinstance(pattern, ast.MatchAs) and pattern.pattern is not None:
            self._walk_pattern(pattern.pattern, scopes, free, chains, site)
            return
        if isinstance(pattern, ast.MatchAs):
            return
        # MatchStar / MatchSingleton 没有需要读取的外部表达式

    def _walk_match(
        self,
        node: ast.Match,
        scopes: list[_Scope],
        free: set[str],
        chains: set[str],
        site: str,
    ) -> None:
        self._walk_expr(node.subject, scopes, free, chains, site)
        for case in node.cases:
            self._walk_pattern(case.pattern, scopes, free, chains, site)
            if case.guard is not None:
                self._walk_expr(case.guard, scopes, free, chains, site)
            for stmt in case.body:
                self._walk_stmt(stmt, scopes, free, chains, site)

    def _walk_try(
        self,
        node: Any,
        scopes: list[_Scope],
        free: set[str],
        chains: set[str],
        site: str,
    ) -> None:
        for stmt in node.body:
            self._walk_stmt(stmt, scopes, free, chains, site)
        for handler in node.handlers:
            if handler.type is not None:
                self._walk_expr(handler.type, scopes, free, chains, site)
            for stmt in handler.body:
                self._walk_stmt(stmt, scopes, free, chains, site)
        for stmt in [*node.orelse, *node.finalbody]:
            self._walk_stmt(stmt, scopes, free, chains, site)

    def _walk_target_reads(
        self,
        target: ast.AST,
        scopes: list[_Scope],
        free: set[str],
        chains: set[str],
        site: str,
    ) -> None:
        if isinstance(target, ast.Name):
            return
        if isinstance(target, (ast.Tuple, ast.List)):
            for element in target.elts:
                self._walk_target_reads(element, scopes, free, chains, site)
            return
        if isinstance(target, ast.Starred):
            self._walk_target_reads(target.value, scopes, free, chains, site)
            return
        if isinstance(target, ast.Attribute):
            self._walk_expr(target.value, scopes, free, chains, site)
            return
        if isinstance(target, ast.Subscript):
            self._walk_expr(target.value, scopes, free, chains, site)
            self._walk_expr(target.slice, scopes, free, chains, site)
            return
        self._walk_expr(target, scopes, free, chains, site)

    def _walk_stmt(
        self,
        node: ast.stmt,
        scopes: list[_Scope],
        free: set[str],
        chains: set[str],
        site: str,
    ) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for decorator in node.decorator_list:
                self._walk_expr(decorator, scopes, free, chains, site)
            self._walk_arguments_outer(node.args, scopes, free, chains, site)
            if node.returns is not None:
                self._walk_expr(node.returns, scopes, free, chains, site)
            child_scope = _collect_scope(node.body)
            child_scope.bindings.update(_argument_names(node.args))
            nested_site = f"{site}.{node.name}"
            child_scopes = [child_scope, *scopes]
            for stmt in node.body:
                self._walk_stmt(stmt, child_scopes, free, chains, nested_site)
            return
        if isinstance(node, ast.ClassDef):
            for decorator in node.decorator_list:
                self._walk_expr(decorator, scopes, free, chains, site)
            for base in node.bases:
                self._walk_expr(base, scopes, free, chains, site)
            for keyword in node.keywords:
                self._walk_expr(keyword.value, scopes, free, chains, site)
            child_scope = _collect_scope(node.body)
            for stmt in node.body:
                self._walk_stmt(stmt, [child_scope, *scopes], free, chains, site)
            return
        if isinstance(node, ast.Assign):
            self._walk_expr(node.value, scopes, free, chains, site)
            for target in node.targets:
                self._walk_target_reads(target, scopes, free, chains, site)
            return
        if isinstance(node, ast.AnnAssign):
            self._walk_expr(node.annotation, scopes, free, chains, site)
            if node.value is not None:
                self._walk_expr(node.value, scopes, free, chains, site)
            self._walk_target_reads(node.target, scopes, free, chains, site)
            return
        if isinstance(node, ast.AugAssign):
            self._walk_expr(node.value, scopes, free, chains, site)
            if isinstance(node.target, ast.Name):
                if self._is_external(node.target.id, scopes):
                    free.add(node.target.id)
            else:
                self._walk_target_reads(node.target, scopes, free, chains, site)
            return
        if isinstance(node, (ast.For, ast.AsyncFor)):
            self._walk_expr(node.iter, scopes, free, chains, site)
            self._walk_target_reads(node.target, scopes, free, chains, site)
            for stmt in [*node.body, *node.orelse]:
                self._walk_stmt(stmt, scopes, free, chains, site)
            return
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                self._walk_expr(item.context_expr, scopes, free, chains, site)
                if item.optional_vars is not None:
                    self._walk_target_reads(item.optional_vars, scopes, free, chains, site)
            for stmt in node.body:
                self._walk_stmt(stmt, scopes, free, chains, site)
            return
        if isinstance(node, ast.Try) or _is_try_star(node):
            self._walk_try(node, scopes, free, chains, site)
            return
        if isinstance(node, ast.Match):
            self._walk_match(node, scopes, free, chains, site)
            return
        if isinstance(node, ast.If):
            self._walk_expr(node.test, scopes, free, chains, site)
            for stmt in [*node.body, *node.orelse]:
                self._walk_stmt(stmt, scopes, free, chains, site)
            return
        if isinstance(node, ast.While):
            self._walk_expr(node.test, scopes, free, chains, site)
            for stmt in [*node.body, *node.orelse]:
                self._walk_stmt(stmt, scopes, free, chains, site)
            return
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            return
        if isinstance(node, (ast.Global, ast.Nonlocal, ast.Pass, ast.Break, ast.Continue)):
            return
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                self._walk_expr(child, scopes, free, chains, site)
            elif isinstance(child, ast.stmt):
                self._walk_stmt(child, scopes, free, chains, site)


def analyze(source: str, package: str = "") -> Analysis:
    """静态分析模块源码；不执行目标代码。"""
    return _ModuleAnalyzer(source, package).run()
