"""补丁定义：替换 build_headers，归属 client_a。

主分支的 demo_module.py 不需要任何改动。
"""

from __future__ import annotations

from funcpatch import manifest_from_functions, patch

TARGET = "examples.basic.demo_module"


@patch(f"{TARGET}:build_headers", owner="client_a")
def build_headers(user: str) -> dict[str, str]:
    """定制方的完整实现。"""
    return {
        "X-Source": "client_a",
        "X-Tenant": "alpha",
        "X-User": user.upper(),
    }


manifest = manifest_from_functions()
