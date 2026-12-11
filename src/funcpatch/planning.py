"""把分析结果落成清单里的引用。

替代实现引用的每个符号都要有归属：
- 本清单里的其它替换单元 → REPLACE，运行时绑定到替换后的实现
- 宿主模块已有、且与基线一致的符号 → VERIFY，带基线指纹，漂移则拒绝应用
- 基线里没有的定义 → 源码随单元部署（prelude），部署后不依赖原模块
- 静态锚定不了的 → Uncertainty，记录而不丢弃

生成期（读 git blob）与声明期（读运行时源码）只在基线的来源上不同，归属规则
走同一套。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from .analysis import Analysis, Uncertainty, is_builtin
from .fingerprint import fingerprint
from .manifest import REPLACE, VERIFY, Reference
from .resolve import MODULE
from .sources import CLASS, FUNCTION, VALUE, Definition

_KIND_ORDER = (
    FUNCTION,
    "classmethod",
    "staticmethod",
    "property_get",
    "property_set",
    CLASS,
    VALUE,
)


@dataclass(frozen=True)
class Baseline:
    """基线源码的查询接口。"""

    definition: Callable[[str, str], tuple[str, Definition] | None]  # (模块, 属性路径)
    is_module: Callable[[str], bool]  # 模块名 -> 基线里是否存在该模块
    # (模块, 名字) -> 该模块是否绑定这个名字：定义或 import 进来的都算。
    # 重导出（from .x import Y）也是模块对外暴露的符号。
    binds: Callable[[str, str], bool] = lambda _module, _name: False
    # 模块名 -> 目标环境里是否存在该模块。用来区分"第三方（由环境提供）"与
    # "项目内新增、但目标环境没有的模块"。
    exists: Callable[[str], bool] = lambda _module: False


@dataclass
class Collected:
    """一个定义的引用、盲区与随单元部署的源码。"""

    references: list[Reference] = field(default_factory=list)
    uncertainties: list[Uncertainty] = field(default_factory=list)
    prelude: list[str] = field(default_factory=list)
    # 目标环境里不存在的项目内符号：这个单元无法在那份环境部署
    unsupported: list[str] = field(default_factory=list)


def any_kind(table: dict[tuple[str, str], Definition], path: str) -> tuple[str, Definition] | None:
    """按属性路径查定义，不指定种类；找不到返回 None。"""
    for kind in _KIND_ORDER:
        definition = table.get((path, kind))
        if definition is not None:
            return kind, definition
    return None


class Planner:
    """引用规划器。

    host 是代码部署到的模块；defs / analysis 是被分析源码里的定义与引用关系。
    生成期两者是同一个模块；声明期 defs 来自插件模块，host 是目标模块。
    """

    def __init__(
        self,
        host: str,
        defs: dict[tuple[str, str], Definition],
        analysis: Analysis,
        planned: set[str],
        baseline: Baseline,
        local_targets: dict[str, str] | None = None,
    ) -> None:
        self.host = host
        self.defs = defs
        self.analysis = analysis
        self.planned = planned
        self.baseline = baseline
        # 本地名字 -> 它声明替换的目标（声明名与目标属性名不同时用）
        self.local_targets = local_targets or {}

    # ---- 单个符号 ----

    def _module_origin(self, origin: str) -> str | None:
        """导入来源指向的模块；指向的是模块里的符号时返回 None。

        ``import a.b as ab`` 与 ``from a import b``（b 是子模块）都指向模块。
        """
        if ":" not in origin:
            return origin
        module, _sep, path = origin.partition(":")
        if "." not in path and self.baseline.is_module(f"{module}.{path}"):
            return f"{module}.{path}"
        return None

    def imported(self, name: str, origin: str) -> Reference:
        """导入名 -> 引用。模块导入按模块引用，符号导入按符号引用。"""
        module = self._module_origin(origin)
        if module is not None:
            return Reference(target=module, kind=MODULE, mode=VERIFY, name=name)
        return self.symbol(name, origin, FUNCTION)

    def symbol(self, name: str, target: str, kind: str) -> Reference:
        """一个确定的符号 -> 引用。"""
        if target in self.planned:
            return Reference(target=target, kind=kind, mode=REPLACE, name=name)
        module, _sep, path = target.partition(":")
        found = self.baseline.definition(module, path)
        if found is None:
            return Reference(target=target, kind=kind, mode=VERIFY, name=name)
        return self._verified(name, target, found)

    def _missing_symbol(self, origin: str) -> str | None:
        """目标环境里不存在的项目内符号。

        来源模块在目标环境里存在、但这个符号没有（典型情况：定制分支新增的
        函数）时，替换实现引用它必然失败，这个单元不能部署。来源模块整体不在
        目标环境里（标准库、第三方）则属于目标环境提供，不在此列。
        """
        if ":" not in origin:
            return None
        module, _sep, path = origin.partition(":")
        if not self.baseline.is_module(module):
            # 目标环境没有这个模块：项目内新增模块的符号无法解析，第三方由环境提供。
            return f"{module}:{path}" if self.baseline.exists(module) else None
        if "." not in path and self.baseline.is_module(f"{module}.{path}"):
            return None  # from app import helpers：helpers 是子模块
        if self.baseline.binds(module, path) or f"{module}:{path}" in self.planned:
            return None
        return f"{module}:{path}"

    def _verified(self, name: str, target: str, found: tuple[str, Definition]) -> Reference:
        kind, definition = found
        return Reference(
            target=target,
            kind=kind,
            mode=VERIFY,
            name=name,
            # 常量与类属性在运行时取不到源码，无法比对指纹，只要求存在。
            base_fingerprint="" if kind == VALUE else fingerprint(definition.code),
        )

    def module_attr(self, origin: str, chain: str) -> Reference | None:
        """模块别名上的属性链，如 helpers.compute -> "app.helpers:compute"。

        基线里没有这个模块（标准库、第三方）时返回 None：由目标环境提供。
        """
        if not self.baseline.is_module(origin):
            return None
        parts = chain.split(".")
        index = len(parts)
        while index > 0 and not self.baseline.is_module(f"{origin}.{'.'.join(parts[:index])}"):
            index -= 1
        module = origin if index == 0 else f"{origin}.{'.'.join(parts[:index])}"
        path = ".".join(parts[index:])
        if not path:
            return None  # 访问的是子模块本身，已由导入绑定覆盖
        return self.symbol("", f"{module}:{path}", FUNCTION)

    # ---- 一个定义的全部引用 ----

    def local(self, name: str) -> tuple[str, Definition] | None:
        """被分析源码里的顶层定义（任意种类）。"""
        return any_kind({k: v for k, v in self.defs.items() if k[0] == name}, name)

    def collect(self, path: str) -> Collected:
        """一个定义引用的全部符号，按依赖顺序收齐。"""
        result = Collected()
        bundled: set[str] = set()
        self._collect(path, result, bundled)
        # 模块级 import * 让每个单元都可能引用到静态看不到的名字。
        result.uncertainties.extend(
            Uncertainty(u.kind, f"{self.host}: {u.site}", u.policy)
            for u in self.analysis.uncertainties
            if u.kind == "import_star"
        )
        # 同一名字在源码里出现多次是常态：引用与盲区都按内容去重。
        result.references = list(dict.fromkeys(result.references))
        result.uncertainties = list(dict.fromkeys(result.uncertainties))
        return result

    def _dynamic(self, result: Collected, *paths: str) -> None:
        """记录这些定义里的动态引用（getattr / eval / exec / __import__）。"""
        result.uncertainties.extend(
            Uncertainty(u.kind, f"{self.host}:{u.site}", u.policy)
            for u in self.analysis.uncertainties
            if u.kind != "import_star" and u.site in paths
        )

    def _collect(self, path: str, result: Collected, bundled: set[str]) -> None:
        own_name = path.rpartition(".")[2]
        self._dynamic(result, path)

        def bundle(name: str, definition: Definition) -> None:
            if name in bundled:
                return
            bundled.add(name)
            self._collect(name, result, bundled)  # 先收依赖：定义按依赖顺序排在前面
            if definition.kind == CLASS:
                prefix = f"{name}."
                members = tuple(p for p, _k in self.defs if p.startswith(prefix))
                self._dynamic(result, *members)
            result.prelude.append(definition.code)

        for name in self.analysis.free.get(path, ()):
            if name == own_name or is_builtin(name):
                continue
            origin = self.analysis.imports.get(name)
            if origin is not None:
                missing = self._missing_symbol(origin)
                if missing is not None:
                    result.unsupported.append(missing)
                    continue
                result.references.append(self.imported(name, origin))
                continue
            found = self.local(name)
            if found is None:
                # 源码里没有这个名字：只能来自宿主模块
                host_def = self.baseline.definition(self.host, name)
                if host_def is None:
                    result.uncertainties.append(
                        Uncertainty("unresolved", f"{self.host}:{path}: {name}")
                    )
                else:
                    result.references.append(self._verified(name, f"{self.host}:{name}", host_def))
                continue
            kind, definition = found
            declared = self.local_targets.get(name)
            if declared is not None and declared in self.planned:
                result.references.append(Reference(declared, kind, REPLACE, name))
                continue
            target = f"{self.host}:{name}"
            if target in self.planned:
                result.references.append(Reference(target, kind, REPLACE, name))
                continue
            host_def = self.baseline.definition(self.host, name)
            if host_def is not None and fingerprint(host_def[1].code) == fingerprint(
                definition.code
            ):
                result.references.append(self._verified(name, target, host_def))
            else:
                bundle(name, definition)  # 宿主模块没有或已不同：随单元部署

        for chain in self.analysis.chains.get(path, ()):
            root, _sep, rest = chain.partition(".")
            if root in ("self", "cls"):
                continue  # 实例属性与方法在调用时解析
            origin = self.analysis.imports.get(root)
            module = self._module_origin(origin) if origin is not None else None
            if module is not None:
                missing = self._missing_symbol(f"{module}:{rest}")
                if missing is not None:
                    result.unsupported.append(missing)
                    continue
                ref = self.module_attr(module, rest)
                if ref is not None:
                    result.references.append(ref)
            elif (root, CLASS) in self.defs:
                target = f"{self.host}:{chain}"
                member = any_kind(self.defs, chain)
                host_def = self.baseline.definition(self.host, chain)
                if target in self.planned and member is not None:
                    result.references.append(Reference(target, member[0], REPLACE))
                elif (
                    host_def is not None
                    and member is not None
                    and fingerprint(host_def[1].code) == fingerprint(member[1].code)
                ):
                    result.references.append(self._verified("", target, host_def))
                elif root not in bundled:
                    bundle(root, self.defs[(root, CLASS)])
