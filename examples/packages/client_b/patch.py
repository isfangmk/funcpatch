"""示例：定制方 B 的补丁包，与 A 改同一个目标函数。

entry point 指向返回补丁清单的函数（本例用函数形式）。

部署时通过 FUNC_PATCH_OWNER=client_a 或 client_b 决定谁生效；
两个包同时安装时也只有一个 owner 生效，另一个记冲突。
"""

from __future__ import annotations

from funcpatch import manifest_from_functions, patch


@patch("app.core.config:Settings.build_headers", owner="client_b")
def build_headers(self, cookie: str | None = None) -> dict[str, str]:
    """定制方 B 的完整实现：函数体由补丁拥有。"""
    headers = {
        "Content-Type": "application/json",
        "X-Tenant": "client-b",
        "X-Custom-Auth": "enabled",
    }
    if cookie:
        headers["cookie"] = cookie
    return headers


def manifest():
    """entry point 指向本函数，返回清单供 funcpatch 发现。"""
    return manifest_from_functions(owner="client_b")
