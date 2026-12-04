"""最小示例的补丁定义。

用 @patch 声明"改哪里(target)、谁负责(owner)"，替代实现函数体由补丁拥有。
主分支的 demo_module.py 不需要任何改动。
"""

from __future__ import annotations

from funcpatch import patch

TARGET_MODULE = "examples.basic.demo_module"


@patch(f"{TARGET_MODULE}:build_headers", owner="client_a")
def build_headers(user: str) -> dict[str, str]:
    """定制方的完整实现：函数体由补丁拥有。"""
    return {
        "X-Source": "client_a",
        "X-Tenant": "alpha",
        "X-User": user.upper(),
    }
