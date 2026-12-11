"""定制方 B 的补丁包：与 A 改同一个目标，归属不同 owner。"""

from __future__ import annotations

from funcpatch import manifest_from_functions, patch

TARGET = "examples.basic.demo_module"


@patch(f"{TARGET}:build_headers", owner="client_b")
def build_headers(user: str) -> dict[str, str]:
    """定制方 B 的完整实现。"""
    return {"X-Source": "client_b", "X-Tenant": "beta", "X-User": user}


def manifest():
    """entry point 指向本函数：返回清单供 funcpatch 发现。"""
    return manifest_from_functions(owner="client_b")
