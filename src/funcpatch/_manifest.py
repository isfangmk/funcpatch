"""补丁清单数据模型：funcpatch 的一等交付物。

commit-gen 生成可序列化、可审计、可 review 的 PatchManifest。
清单描述需要 by-value 部署的符号单元与 by-reference 引用的外部符号。

身份锚点用稳定 symbol_id（模块路径 + 原始 qualname + 定义 span + blob sha），
与当前名字解耦——这是重命名、递归、同名定义问题的总钥匙。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from ._hash import hash_source


def make_symbol_id(module: str, qualname: str, span: str, blob: str) -> str:
    """稳定符号身份：改名不变（span/blob 取自首次定义）。"""
    return hash_source(f"{module}|{qualname}|{span}|{blob}")


@dataclass(frozen=True)
class TargetLocator:
    """结构化目标定位，取代裸的 (module, attr) 字符串二元组。"""

    module: str
    path: tuple[str, ...]
    descriptor_kind: Literal[
        "function",
        "classmethod",
        "staticmethod",
        "property_get",
        "property_set",
        "property_delete",
    ] = "function"
    discriminator: str = ""
    expect_hash: str = ""
    expect_deps_hash: str = ""
    expect_external_hash: str = ""

    @property
    def attr_path(self) -> str:
        return ".".join(self.path)

    @property
    def target(self) -> str:
        return f"{self.module}:{self.attr_path}"


@dataclass(frozen=True)
class Dep:
    """一个依赖引用及其解析策略。"""

    name: str
    resolution: Literal["by_value", "by_reference", "builtin", "unsure"]
    target: str = ""
    site: str = ""


@dataclass(frozen=True)
class ExternalRef:
    """by-reference 依赖：未改动，目标环境必须存在且 hash 匹配。"""

    external_id: str
    module: str
    qualname: str
    kind: str = "function"
    discriminator: str = ""
    expect_hash: str = ""
    on_mismatch: Literal["reject", "promote_to_value"] = "reject"


@dataclass(frozen=True)
class SymbolRename:
    """符号级重命名映射：旧限定名 -> 新 symbol_id。"""

    old_qualname: str
    old_module: str
    symbol_id: str


@dataclass(frozen=True)
class Uncertainty:
    """静态分析盲区，禁止静默丢弃。"""

    kind: Literal["getattr", "eval", "exec", "import_star", "dynamic_import", "unresolved"]
    site: str
    policy: Literal["conservative_include", "trace_required", "reject"] = "conservative_include"


def _descriptor_kind(source: str) -> str:
    """从函数源码的装饰器推断描述符种类；async 不算描述符。"""
    stripped = source.lstrip()
    if stripped.startswith("@staticmethod"):
        return "staticmethod"
    if stripped.startswith("@classmethod"):
        return "classmethod"
    if stripped.startswith("@property"):
        return "property_get"
    first_line = stripped.split("\n", 1)[0]
    if stripped.startswith("@") and ".setter" in first_line:
        return "property_set"
    if stripped.startswith("@") and ".deleter" in first_line:
        return "property_delete"
    return "function"


@dataclass(frozen=True)
class SymbolUnit:
    """需要 by-value 部署的符号单元。"""

    symbol_id: str
    kind: Literal[
        "function",
        "async_function",
        "property_getter",
        "property_setter",
        "property_deleter",
        "classmethod",
        "staticmethod",
        "class",
        "decorator",
    ]
    name: str
    qualname: str
    module: str
    locator: TargetLocator
    aliases: tuple[str, ...] = ()
    discriminator: str = ""
    payload: str = ""
    decoration: tuple[str, ...] = ()
    deps: tuple[Dep, ...] = ()
    expect_base_hash: str = ""
    replacement_hash: str = ""

    @staticmethod
    def from_function(
        target_module: str,
        target_attr: str,
        func: Any,
        *,
        expect_hash: str = "",
    ) -> SymbolUnit:
        """从 Python 函数对象构造补丁单元，用于不依赖 commit 的插件开发。

        func 必须是写在真实 .py 文件里的函数（inspect 能取到源码）；
        expect_hash 为空时从目标模块的当前实现读取并计算。
        """
        import importlib

        from ._hash import canonical_hash, source_of

        source = source_of(func)
        if source is None:
            raise ValueError(f"无法取到 {func!r} 的源码；插件函数必须定义在真实 .py 文件中")

        # 剥掉 funcpatch 自己的 @patch(...) 装饰器：它只在插件模块里有意义，
        # exec 到目标模块命名空间时不存在。保留 @staticmethod/@property 等
        # 描述符装饰器（它们决定目标访问语义）。
        import textwrap

        import libcst as cst

        source = textwrap.dedent(source)
        tree = cst.parse_module(source)
        for stmt in tree.body:
            if isinstance(stmt, cst.FunctionDef):
                kept = [
                    d
                    for d in stmt.decorators
                    if not (
                        isinstance(d.decorator, cst.Call)
                        and isinstance(d.decorator.func, cst.Name)
                        and d.decorator.func.value == "patch"
                    )
                ]
                source = cst.Module([]).code_for_node(stmt.with_changes(decorators=kept))
                break

        if not expect_hash:
            module = importlib.import_module(target_module)
            obj: Any = module
            for seg in target_attr.split("."):
                obj = getattr(obj, seg)
            if isinstance(obj, (classmethod, staticmethod)):
                obj = obj.__func__
            if isinstance(obj, property):
                descriptor = _descriptor_kind(source)
                obj = (
                    obj.fset
                    if descriptor == "property_set"
                    else obj.fdel
                    if descriptor == "property_delete"
                    else obj.fget
                )
                if obj is None:
                    raise ValueError(f"目标 {target_module}:{target_attr} 不含对应的 property 实现")
            target_source = source_of(obj) if callable(obj) else None
            if target_source is None:
                raise ValueError(
                    f"无法取到目标 {target_module}:{target_attr} 的源码，请显式传 expect_hash"
                )
            expect_hash = canonical_hash(target_source)

        name = func.__name__
        path = tuple(target_attr.split("."))
        descriptor_kind = _descriptor_kind(source)
        kind_map = {
            "staticmethod": "staticmethod",
            "classmethod": "classmethod",
            "property_get": "property_getter",
            "property_set": "property_setter",
            "property_delete": "property_deleter",
        }
        kind = kind_map.get(descriptor_kind, "function")
        if kind == "function" and source.lstrip().startswith("async def "):
            kind = "async_function"

        symbol_id = make_symbol_id(target_module, target_attr, canonical_hash(source), expect_hash)
        locator = TargetLocator(
            module=target_module,
            path=path,
            descriptor_kind=descriptor_kind,  # type: ignore[arg-type]
        )
        return SymbolUnit(
            symbol_id=symbol_id,
            kind=kind,  # type: ignore[arg-type]
            name=name,
            qualname=target_attr,
            module=target_module,
            locator=locator,
            payload=source,
            expect_base_hash=expect_hash,
            replacement_hash=canonical_hash(source),
        )


@dataclass(frozen=True)
class PatchManifest:
    """完整补丁清单：funcpatch 的核心交付物。"""

    schema_version: int = 1
    base_commit: str = ""
    head_commit: str = ""
    owner: str = ""
    units: tuple[SymbolUnit, ...] = ()
    externals: tuple[ExternalRef, ...] = ()
    renames: tuple[SymbolRename, ...] = ()
    uncertainties: tuple[Uncertainty, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """序列化为可审计字典（递归转换嵌套 dataclass，可直接 json.dumps）。"""
        from dataclasses import asdict

        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PatchManifest:
        """从字典完整还原（与 to_dict 往返一致）。"""

        def dep(d: dict[str, Any]) -> Dep:
            return Dep(**d)

        def locator(d: dict[str, Any]) -> TargetLocator:
            return TargetLocator(**d)

        def unit(d: dict[str, Any]) -> SymbolUnit:
            return SymbolUnit(
                **{
                    **d,
                    "locator": locator(d["locator"]),
                    "deps": tuple(dep(x) for x in d.get("deps", [])),
                }
            )

        return cls(
            schema_version=data.get("schema_version", 1),
            base_commit=data.get("base_commit", ""),
            head_commit=data.get("head_commit", ""),
            owner=data.get("owner", ""),
            units=tuple(unit(u) for u in data.get("units", [])),
            externals=tuple(ExternalRef(**e) for e in data.get("externals", [])),
            renames=tuple(SymbolRename(**r) for r in data.get("renames", [])),
            uncertainties=tuple(Uncertainty(**u) for u in data.get("uncertainties", [])),
            metadata=data.get("metadata", {}),
        )
