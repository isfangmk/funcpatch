"""独立补丁包示例：entry point 发现 + owner 选择。

先安装两个补丁包：

    pip install -e examples/packages/client_a -e examples/packages/client_b

再按 owner 运行：

    FUNC_PATCH_OWNER=client_a python -m examples.packages.run
    FUNC_PATCH_OWNER=client_b python -m examples.packages.run
"""

from __future__ import annotations

from funcpatch import bootstrap, discover_manifests, load_selection, shutdown

from ..basic import demo_module


def main() -> None:
    manifests = discover_manifests()
    if not manifests:
        print("未发现补丁包。先安装：")
        print("  pip install -e examples/packages/client_a -e examples/packages/client_b")
        return

    print("发现清单:", [(m.owner, len(m.units)) for m in manifests])
    owner = load_selection().owner
    print("选中 owner:", owner or "<未配置>")

    before = demo_module.build_headers("alice")
    registry = bootstrap(manifests)
    after = demo_module.build_headers("alice")
    print("补丁前:", before)
    print("补丁后:", after)
    applied = ("examples.basic.demo_module:build_headers",)
    assert registry.applied_targets == (applied if owner in ("client_a", "client_b") else ())

    expected = {
        "client_a": {"X-Source": "client_a", "X-User": "ALICE"},
        "client_b": {"X-Source": "client_b", "X-Tenant": "beta", "X-User": "alice"},
    }.get(owner, before)
    assert after == expected

    shutdown()
    assert demo_module.build_headers("alice") == before
    print("独立补丁包示例通过。")


if __name__ == "__main__":
    main()
