"""依赖闭包分析：用 LibCST 静态求符号依赖的传递闭包。

漏依赖（欠近似）会破坏被替换函数；多带依赖（过近似）通常无害。
因此这里做静态过近似闭包：从改动符号出发，沿名字引用做不动点迭代，
自边/互边靠 seen 终止，不无限展开。

函数边界用 CST 节点身份管理，同名嵌套函数不会误结束外层定义。
局部名按函数作用域栈隔离；赋值前被读取的名字仍视为外部依赖，
避免 x = x() 这类自我遮蔽导致漏边。

静态分析不到的动态引用（getattr / eval / exec / import_star）标记为
Uncertainty，禁止静默丢弃。
"""

from __future__ import annotations

import libcst as cst

from ._manifest import Uncertainty


def analyze_dependencies(source: str) -> tuple[dict[str, tuple[str, ...]], tuple[Uncertainty, ...]]:
    """分析模块源码，返回 {符号名: 直接依赖名集合} 与不确定性清单。"""
    module = cst.parse_module(source)

    defined: set[str] = set()
    methods: dict[str, set[str]] = {}
    for stmt in module.body:
        if isinstance(stmt, (cst.FunctionDef, cst.ClassDef)):
            defined.add(stmt.name.value)
        if isinstance(stmt, cst.ClassDef):
            class_name = stmt.name.value
            names: set[str] = set()
            for inner in getattr(stmt.body, "body", ()):
                if isinstance(inner, cst.FunctionDef):
                    names.add(inner.name.value)
            methods[class_name] = names
        elif isinstance(stmt, cst.SimpleStatementLine):
            for small in stmt.body:
                if isinstance(small, cst.Assign):
                    for target in small.targets:
                        if isinstance(target.target, cst.Name):
                            defined.add(target.target.value)

    edges: dict[str, tuple[str, ...]] = {}
    uncertainties: list[Uncertainty] = []

    class Frame:
        """一个函数定义的收集帧，按节点身份区分嵌套层级。"""

        def __init__(
            self, path: str, params: cst.Parameters | None, prefix: list[str], node: cst.FunctionDef
        ) -> None:
            self.path = path
            self.node = node
            self.refs: set[str] = set()
            self.params: set[str] = set()
            self.assigned: set[str] = set()
            self.read_before_assign: set[str] = set()
            self.prefix = list(prefix)
            if params is not None:
                for p in (*params.params, *params.posonly_params, *params.kwonly_params):
                    self.params.add(p.name.value)
                for star in (params.star_arg, params.star_kwarg):
                    if star is not None and hasattr(star, "name"):
                        name = star.name  # type: ignore[union-attr]
                        self.params.add(name if isinstance(name, str) else name.value)

        def is_local(self, name: str) -> bool:
            """名字是否为当前帧的局部名；赋值前读过的名字不算局部，保留外部依赖。"""
            if name in self.params:
                return True
            return name in self.assigned and name not in self.read_before_assign

    class Collector(cst.CSTVisitor):
        def __init__(self) -> None:
            self.stack: list[Frame] = []
            self.prefix: list[str] = []
            self.attribute_bases: set[int] = set()

        @property
        def current(self) -> Frame | None:
            return self.stack[-1] if self.stack else None

        def visit_FunctionDef(self, node: cst.FunctionDef) -> None:
            prefix = list(self.prefix)
            path = ".".join([*prefix, node.name.value])
            # 每个函数定义都建独立帧：嵌套函数的局部名不污染外层。
            # 离开时把嵌套帧的 refs 合并到外层帧，保证补丁部署外层函数时
            # 仍带上嵌套函数用到的依赖。
            self.stack.append(Frame(path, node.params, prefix, node))

        def leave_FunctionDef(self, original_node: cst.FunctionDef) -> None:
            # 节点身份精确匹配：同名嵌套函数不会误结束外层定义。
            if not self.stack:
                return
            top = self.stack[-1]
            if top.node is not original_node:
                return
            frame = self.stack.pop()
            if self.stack:
                self.stack[-1].refs.update(frame.refs)
            else:
                edges[frame.path] = tuple(sorted(frame.refs))

        def visit_ClassDef(self, node: cst.ClassDef) -> None:
            self.prefix.append(node.name.value)

        def leave_ClassDef(self, original_node: cst.ClassDef) -> None:
            if self.prefix:
                self.prefix.pop()

        def visit_Assign(self, node: cst.Assign) -> None:
            frame = self.current
            if frame is None:
                return

            # 赋值右侧的读取先于赋值生效：先记录 RHS 里的名字，
            # 再标记 LHS 为局部，避免 x = x() 被误判为纯局部而丢依赖。
            class RhsReader(cst.CSTVisitor):
                def __init__(self, target: Frame) -> None:
                    self.target = target

                def visit_Name(self, node: cst.Name) -> None:
                    if node.value in defined:
                        self.target.read_before_assign.add(node.value)
                        self.target.refs.add(node.value)

            node.value.visit(RhsReader(frame))
            for target in node.targets:
                if isinstance(target.target, cst.Name):
                    frame.assigned.add(target.target.value)

        def visit_Attribute(self, node: cst.Attribute) -> None:
            frame = self.current
            if frame is None or not isinstance(node.value, cst.Name):
                return
            base = node.value.value
            attr = node.attr.value
            # 基名已按属性路径解析，避免 visit_Name 再产出悬空的类名依赖。
            self.attribute_bases.add(id(node.value))
            if base in ("self", "cls") and frame.prefix:
                qualified = ".".join([*frame.prefix, attr])
                if qualified in defined or attr in methods.get(frame.prefix[-1], set()):
                    frame.refs.add(qualified)
            elif base in defined and attr in methods.get(base, set()):
                frame.refs.add(f"{base}.{attr}")

        def visit_Name(self, node: cst.Name) -> None:
            frame = self.current
            if frame is None or node.value in ("self", "cls"):
                return
            if id(node) in self.attribute_bases:
                return
            name = node.value
            if name == frame.path.split(".")[-1] or frame.is_local(name):
                return
            # 赋值右侧的读取先于赋值生效：记录为"赋值前读"，保留外部依赖。
            if name in defined:
                frame.read_before_assign.add(name)
                frame.refs.add(name)

        def visit_Call(self, node: cst.Call) -> None:
            func = node.func
            if isinstance(func, cst.Name):
                if func.value in ("getattr", "eval", "exec"):
                    uncertainties.append(
                        Uncertainty(
                            kind=func.value,  # type: ignore[arg-type]
                            site=f"call:{func.value}",
                            policy="trace_required",
                        )
                    )
                elif func.value == "__import__":
                    uncertainties.append(Uncertainty(kind="dynamic_import", site="call:__import__"))

        def visit_ImportFrom(self, node: cst.ImportFrom) -> None:
            if isinstance(node.names, cst.ImportStar):
                uncertainties.append(
                    Uncertainty(kind="import_star", site="import:*", policy="trace_required")
                )

    module.visit(Collector())
    unique: dict[tuple[str, str], Uncertainty] = {}
    for u in uncertainties:
        unique[(u.kind, u.site)] = u
    return edges, tuple(unique.values())


def transitive_closure(
    edges: dict[str, tuple[str, ...]], roots: tuple[str, ...]
) -> tuple[str, ...]:
    """从 roots 出发求传递闭包（含 roots），自边/互边靠 seen 终止。"""
    seen: set[str] = set()
    queue = list(roots)
    while queue:
        name = queue.pop(0)
        if name in seen:
            continue
        seen.add(name)
        queue.extend(dep for dep in edges.get(name, ()) if dep not in seen)
    return tuple(sorted(seen))
