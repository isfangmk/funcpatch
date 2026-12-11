"""主分支代码：compute 依赖同模块的 scale。"""

from __future__ import annotations

BASE = 2


def scale(x: int) -> int:
    return x * BASE


def compute(x: int) -> int:
    return scale(x) + 1
