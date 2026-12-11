"""定制方 A 的补丁包：与主分支代码分离，独立分发。"""

from __future__ import annotations

from funcpatch import manifest_from_functions, patch

TARGET = "examples.basic.demo_module"


@patch(f"{TARGET}:build_headers", owner="client_a")
def build_headers(user: str) -> dict[str, str]:
    """定制方 A 的完整实现。"""
    return {"X-Source": "client_a", "X-User": user.upper()}


def manifest():
    """entry point 指向本函数：返回清单供 funcpatch 发现。"""
    return manifest_from_functions(owner="client_a")
