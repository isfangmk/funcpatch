"""进程级目标占用表：把"单一生效"从单实例提升到整个进程。

用弱引用记录"哪个 Registry 占用了哪个目标"，跨 Registry 实例也成立。
占用检查与登记在同一把锁内完成，避免并发下两个 owner 同时生效。
property 各 part 视为不同占用键。
"""

from __future__ import annotations

import threading
import weakref
from dataclasses import dataclass
from typing import Any


@dataclass
class _Claim:
    owner: str
    registry: weakref.ReferenceType[Any]
    key: str


_LOCK = threading.RLock()
_CLAIMS: dict[str, _Claim] = {}


def claim_key(target: str, property_part: str = "get") -> str:
    """property 的 get/set/delete 视为不同目标。"""
    return f"{target}#{property_part}" if property_part != "get" else target


def claim_target(target: str, owner: str, registry: Any, *, property_part: str = "get") -> bool:
    """在锁内原子地检查并占用目标；已被其他注册表占用则返回 False。"""
    key = claim_key(target, property_part)
    with _LOCK:
        existing = _CLAIMS.get(key)
        if existing is not None:
            live = existing.registry()
            if live is not None and live is not registry:
                return False
        _CLAIMS[key] = _Claim(owner, weakref.ref(registry), key)
        return True


def release_target(target: str, registry: Any, *, property_part: str = "get") -> None:
    """释放自己持有的占用；不是自己的记录不动。"""
    key = claim_key(target, property_part)
    with _LOCK:
        existing = _CLAIMS.get(key)
        if existing is not None and existing.registry() is registry:
            del _CLAIMS[key]


def clear_claim(target: str, *, property_part: str = "get") -> bool:
    """显式释放任意占用。"""
    key = claim_key(target, property_part)
    with _LOCK:
        return _CLAIMS.pop(key, None) is not None


def claims_snapshot() -> dict[str, dict[str, Any]]:
    """导出当前占用情况。"""
    with _LOCK:
        return {
            key: {"owner": c.owner, "alive": c.registry() is not None} for key, c in _CLAIMS.items()
        }


def clear_all() -> None:
    """清空全部占用（测试隔离）。"""
    with _LOCK:
        _CLAIMS.clear()
