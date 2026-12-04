"""源码指纹：funcpatch 版本校验的基础。

所有 hash 统一为 sha256 前 16 位。expect_base_hash / replacement_hash /
expect_deps_hash 都走这里，保证生成期与运行期算法一致。
"""

from __future__ import annotations

import hashlib
import inspect
from collections.abc import Callable
from typing import Any


def hash_source(source: str) -> str:
    """源码文本 -> 16 位指纹。"""
    return hashlib.sha256(source.encode("utf-8")).hexdigest()[:16]


def canonical_source(source: str) -> str:
    """归一化函数源码，供生成期与运行期用同一口径比对。

    docstring 内容不影响函数语义，统一替换为空字符串字面量；用 LibCST 节点
    替换而非按行删除，避免单行函数中 docstring 与函数体同处一行时被整行抹掉。
    多个定义（含嵌套）的 docstring 都会处理。
    """
    import textwrap

    import libcst as cst

    dedented = textwrap.dedent(source)

    class DocstringEraser(cst.CSTTransformer):
        def _strip(self, node: cst.FunctionDef | cst.ClassDef) -> cst.FunctionDef | cst.ClassDef:
            if not node.body.body:
                return node
            first = node.body.body[0]
            # 多行函数首语句是 SimpleStatementLine；单行函数体直接是 Expr 节点。
            if isinstance(first, cst.SimpleStatementLine):
                parts = list(first.body)
                if not (
                    isinstance(parts[0], cst.Expr) and isinstance(parts[0].value, cst.SimpleString)
                ):
                    return node
                parts[0] = parts[0].with_changes(value=cst.SimpleString('""'))
                new_first: cst.BaseStatement = first.with_changes(body=parts)
            elif isinstance(first, cst.Expr) and isinstance(first.value, cst.SimpleString):
                new_first = first.with_changes(value=cst.SimpleString('""'))  # type: ignore[assignment]
            else:
                return node
            return node.with_changes(
                body=node.body.with_changes(body=[new_first, *node.body.body[1:]])
            )

        def leave_FunctionDef(
            self, original_node: cst.FunctionDef, updated_node: cst.FunctionDef
        ) -> cst.FunctionDef:
            return self._strip(updated_node)  # type: ignore[return-value]

        def leave_ClassDef(
            self, original_node: cst.ClassDef, updated_node: cst.ClassDef
        ) -> cst.ClassDef:
            return self._strip(updated_node)  # type: ignore[return-value]

    try:
        tree = cst.parse_module(dedented)
    except Exception:
        return dedented.rstrip("\n") + "\n"
    try:
        return tree.visit(DocstringEraser()).code.rstrip("\n") + "\n"
    except Exception:
        return dedented.rstrip("\n") + "\n"


def canonical_hash(source: str) -> str:
    """归一化源码指纹（用于 expect_base_hash 的跨期比对）。"""
    return hash_source(canonical_source(source))


def source_of(func: Callable[..., Any]) -> str | None:
    """取函数源码；lambda / 内置函数等取不到完整定义时返回 None。"""
    try:
        lines, _start = inspect.getsourcelines(func)
    except (OSError, TypeError):
        return None
    text = "".join(lines)
    stripped = text.strip()
    if "\n" not in stripped and not stripped.startswith(("def ", "async def ", "class ")):
        return None
    return text


def source_hash(func: Callable[..., Any]) -> str:
    """运行时函数源码指纹。

    取不到源码（内置函数 / 交互定义）时退回 code object 字节码，
    保证不抛异常但可能跨进程不稳定——调用方用 source_of 判断。
    """
    source = source_of(func)
    if source is not None:
        return hash_source(source)
    code = getattr(func, "__code__", None)
    return hash_source(repr(code.co_code) if code else repr(func))
