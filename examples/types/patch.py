"""替换各类函数。

种类由目标本身决定：替代实现写普通 def 即可，不需要重复 @classmethod /
@staticmethod / @property。property 的 setter 与 getter 共用一个目标，用
kind="property_set" 指明替换的是哪一部分。
"""

from __future__ import annotations

from funcpatch import manifest_from_functions, patch

TARGET = "examples.types.demo_module"


@patch(f"{TARGET}:fetch", owner="client")
async def fetch(name: str) -> str:
    return f"custom:{name}"


@patch(f"{TARGET}:Settings.theme", owner="client")
def theme(self) -> str:
    return f"custom-{self._theme}"


@patch(f"{TARGET}:Settings.theme", owner="client", kind="property_set")
def theme_setter(self, value: str) -> None:
    self._theme = f"custom-{value}"


@patch(f"{TARGET}:Settings.who", owner="client")
def who(cls) -> str:
    return "custom-who"


@patch(f"{TARGET}:Settings.static", owner="client")
def static() -> str:
    return "custom-static"


manifest = manifest_from_functions()
