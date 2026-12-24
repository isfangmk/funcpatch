"""通过 entry point 自动发现补丁包，并按部署配置选择 owner。"""

from __future__ import annotations

from examples.distributed import shop
from funcpatch import bootstrap, discover_manifests, load_selection, shutdown


def snapshot() -> dict[str, object]:
    return {"price(3)": shop.price(3), "banner": shop.banner()}


def main() -> None:
    selection = load_selection()
    manifests = discover_manifests()
    if not manifests:
        raise SystemExit(
            "未发现补丁清单，请先安装示例插件包：\n"
            "  pip install --no-deps -e examples/distributed/plugin"
        )

    print("发现清单 :", [(item.owner, len(item.units)) for item in manifests])
    baseline = snapshot()
    print("基线状态 :", baseline)

    registry = bootstrap()
    print(f"部署选择 : owner={selection.owner or '<未配置>'} enabled={selection.enabled}")
    print("生效目标 :", registry.applied_targets)
    print("当前状态 :", snapshot())

    selected = any(selection.enabled and selection.owner == item.owner for item in manifests)
    if selected:
        assert snapshot() != baseline
    else:
        # 未配置 owner 或 owner 未命中时不应用任何补丁。
        assert snapshot() == baseline

    restored = shutdown()
    print("回滚数量 :", restored)
    assert snapshot() == baseline


if __name__ == "__main__":
    main()
