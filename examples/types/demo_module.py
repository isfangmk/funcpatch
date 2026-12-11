"""主分支代码：各类可替换目标的示例。"""

from __future__ import annotations


async def fetch(name: str) -> str:
    return f"core:{name}"


class Settings:
    def __init__(self) -> None:
        self._theme = "default"

    @property
    def theme(self) -> str:
        return self._theme

    @theme.setter
    def theme(self, value: str) -> None:
        self._theme = value

    @classmethod
    def who(cls) -> str:
        return f"core-{cls.__name__}"

    @staticmethod
    def static() -> str:
        return "core-static"
