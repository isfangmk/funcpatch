"""按语义归一化的源码指纹。"""

from __future__ import annotations

import ast
import hashlib
import textwrap


class _DocstringStripper(ast.NodeTransformer):
    """删除模块、类、函数体首条字符串形式的 docstring。"""

    @staticmethod
    def _strip_body(body: list[ast.stmt]) -> list[ast.stmt]:
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            return body[1:]
        return body

    def visit_Module(self, node: ast.Module) -> ast.AST:
        node.body = self._strip_body(node.body)
        return self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.AST:
        node.body = self._strip_body(node.body)
        return self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST:
        node.body = self._strip_body(node.body)
        return self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> ast.AST:
        node.body = self._strip_body(node.body)
        return self.generic_visit(node)


def fingerprint(source: str) -> str:
    """把源码归一化为语义等价形式后取 sha256 前 16 位。

    解析失败时退回原文比对，宁可拒绝也不误放行。
    """
    text = textwrap.dedent(source)
    try:
        tree = ast.parse(text)
        normalized = ast.unparse(_DocstringStripper().visit(tree))
    except SyntaxError:
        normalized = text
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
