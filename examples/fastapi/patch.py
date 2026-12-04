"""示例的补丁定义：定制方对 build_headers 的完整替换。

核心服务代码（demo_module.py）零改动；部署时选择 owner=client_a 即生效。
"""

from __future__ import annotations

from funcpatch import manifest_from_functions, patch

TARGET_MODULE = "examples.fastapi.demo_module"


@patch(f"{TARGET_MODULE}:build_headers", owner="client_a")
def build_headers(user: str) -> dict[str, str]:
    """定制方的完整实现：加上租户标识。"""
    return {
        "X-Source": "client_a",
        "X-Tenant": "alpha",
        "X-User": user.upper(),
    }


def manifest():
    """生成本模块的补丁清单。"""
    return manifest_from_functions(owner="client_a")
