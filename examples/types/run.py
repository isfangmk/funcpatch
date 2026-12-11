"""能力示例：替换 async 函数、classmethod、staticmethod 与 property。

python -m examples.types.run
"""

from __future__ import annotations

import asyncio

from funcpatch import Registry

from . import demo_module
from .patch import manifest


def _snapshot() -> tuple[str, str, str, str]:
    settings = demo_module.Settings()
    return (
        asyncio.run(demo_module.fetch("a")),
        settings.theme,
        demo_module.Settings.who(),
        demo_module.Settings.static(),
    )


def main() -> None:
    before = _snapshot()
    print("补丁前:", before)
    assert before == ("core:a", "default", "core-Settings", "core-static")

    registry = Registry(manifest, selected_owner="client", strict=True)
    assert registry.apply()
    print("补丁后:", _snapshot())
    assert _snapshot() == ("custom:a", "custom-default", "custom-who", "custom-static")
    assert asyncio.iscoroutinefunction(demo_module.fetch)
    assert isinstance(demo_module.Settings.__dict__["who"], classmethod)
    assert isinstance(demo_module.Settings.__dict__["static"], staticmethod)

    settings = demo_module.Settings()
    settings.theme = "dark"
    print("setter 后:", settings.theme)
    assert settings.theme == "custom-custom-dark"

    registry.revert_all()
    print("回滚后:", _snapshot())
    assert _snapshot() == before

    print("能力示例通过。")


if __name__ == "__main__":
    main()
