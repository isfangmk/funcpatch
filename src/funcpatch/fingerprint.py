"""源码指纹：基线校验的基础。

清单生成期（读 git blob）与运行期（inspect.getsource）拿到的源码文本在缩进、
docstring 上都可能有差异，因此统一先归一化成 AST 再比对：去 docstring、
去缩进、由 ast.unparse 重新排版。同一份语义代码必然得到同一个指纹。
"""

from __future__ import annotations

import ast
import hashlib
import inspect
import textwrap
from collections.abc import Callable
from typing import Any

FINGERPRINT_LENGTH = 16


def _strip_docstrings(node: ast.AST) -> None:
    """把函数与类的首条字符串语句（docstring）去掉。"""
    for child in ast.walk(node):
        if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        body = child.body
        if not body:
            continue
        first = body[0]
        is_doc = (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        )
        if not is_doc:
            continue
        # 只剩 docstring 时补一条 pass，保证函数体合法。
        child.body = body[1:] if len(body) > 1 else [ast.Pass()]


def _normalize_strings(node: ast.AST) -> None:
    """去掉多行字符串常量里的公共缩进。

    函数体中部允许出现裸字符串字面量（常被当作分段注释），它的换行与缩进是
    字符串内容的一部分。清单生成期用 LibCST 输出定义，`def` 已左移到行首但
    字符串内容保持原样；运行期 inspect.getsource 带外层缩进，去缩进时字符串
    内容也一起减。两侧因此得到不同的常量，合法补丁会被误判为基线漂移。

    统一对常量值去公共缩进：这只是消除外层缩进带来的假差异，文字本身变了
    仍然算不同。
    """
    for child in ast.walk(node):
        if isinstance(child, ast.Constant) and isinstance(child.value, str) and "\n" in child.value:
            child.value = textwrap.dedent(child.value)


def canonical_source(source: str) -> str:
    """把一段定义源码归一化为可稳定比对的形式。"""
    try:
        tree = ast.parse(textwrap.dedent(source))
    except SyntaxError:
        # 取不到可解析的源码时退回原文本：宁可指纹不一致被拒绝，也不误放行。
        return source.strip()
    _strip_docstrings(tree)
    _normalize_strings(tree)
    return ast.unparse(tree)


def fingerprint(source: str) -> str:
    """归一化源码的指纹。"""
    return hashlib.sha256(canonical_source(source).encode("utf-8")).hexdigest()[:FINGERPRINT_LENGTH]


def source_of(func: Callable[..., Any]) -> str | None:
    """取函数源码；lambda、内置函数等取不到完整定义时返回 None。"""
    try:
        text = inspect.getsource(func)
    except (OSError, TypeError):
        return None
    stripped = text.strip()
    if not stripped.startswith(("def ", "async def ", "@", "class ")):
        return None
    return text
