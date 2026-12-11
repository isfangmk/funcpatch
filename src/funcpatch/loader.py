"""引导层：按部署配置选择清单，目标模块导入时自动应用。

bootstrap() 幂等：重复调用返回同一个 Registry。只有选中的 owner 的清单会
注册导入后钩子；目标模块已经导入过时立即应用。shutdown() 回滚全部并清空。
"""

from __future__ import annotations

import importlib
import importlib.metadata
import logging
import pkgutil
import sys
import threading
from collections.abc import Sequence

import wrapt.importer

from .config import Selection, load_selection
from .manifest import PatchManifest
from .registry import Registry

logger = logging.getLogger("funcpatch.loader")

ENTRY_POINT_GROUP = "funcpatch.manifests"
PACKAGE = "funcpatch.manifests"

_LOCK = threading.RLock()
_REGISTRY: Registry | None = None
_HOOKED: set[str] = set()


def get_registry() -> Registry | None:
    """当前进程的注册表；未 bootstrap 时为 None。"""
    return _REGISTRY


def _manifests_in(module: object) -> list[PatchManifest]:
    return [value for value in vars(module).values() if isinstance(value, PatchManifest)]


def discover_manifests() -> list[PatchManifest]:
    """从 entry point 与 funcpatch.manifests 包发现清单；导入失败记日志后跳过。"""
    found: list[PatchManifest] = []
    for entry in importlib.metadata.entry_points(group=ENTRY_POINT_GROUP):
        try:
            value = entry.load()
            manifest = value() if callable(value) else value
        except Exception as exc:
            logger.error("清单 %s 加载失败：%s", entry.name, exc)
            continue
        if isinstance(manifest, PatchManifest):
            found.append(manifest)
    try:
        package = importlib.import_module(PACKAGE)
    except ImportError:
        return found
    paths = getattr(package, "__path__", ())
    for name in [info.name for info in pkgutil.iter_modules(paths)]:
        try:
            module = importlib.import_module(f"{PACKAGE}.{name}")
        except Exception as exc:
            logger.error("清单模块 %s 导入失败：%s", name, exc)
            continue
        found.extend(_manifests_in(module))
    return found


def _on_module_loaded(module: object) -> None:
    registry = _REGISTRY
    name = getattr(module, "__name__", "")
    if registry is None or not name:
        return
    if registry.apply({name}):
        return
    # 清单按模块分批应用；某个模块失败时已装的部分会留在进程里，形成半个清单。
    # 整份回滚，宁可不生效，也不让同一个 owner 的补丁只装一半。
    reverted = registry.revert_all()
    logger.error("模块 %s 的补丁应用失败，已回滚 %d 个已生效单元", name, reverted)


def bootstrap(
    manifests: Sequence[PatchManifest] | None = None,
    selection: Selection | None = None,
) -> Registry:
    """选择清单并注册导入后钩子（幂等）。"""
    global _REGISTRY
    with _LOCK:
        if _REGISTRY is not None:
            return _REGISTRY
        chosen = selection or load_selection()
        candidates = list(manifests) if manifests is not None else discover_manifests()
        merged: PatchManifest | None = None
        for manifest in candidates:
            if not chosen.selects(manifest.owner):
                logger.info("跳过 owner=%s 的清单（当前选中 %r）", manifest.owner, chosen.owner)
                continue
            merged = manifest if merged is None else merged.merged_with(manifest)
        if merged is None:
            logger.warning("没有选中任何清单（owner=%r）：不应用任何补丁", chosen.owner)
            merged = PatchManifest(owner=chosen.owner)
        _REGISTRY = Registry(merged, selected_owner=chosen.owner)
        for module_name in {unit.module for unit in merged.units}:
            loaded = sys.modules.get(module_name)
            if loaded is not None:
                _on_module_loaded(loaded)  # 已经导入过：立即应用
            elif module_name not in _HOOKED:
                _HOOKED.add(module_name)
                wrapt.importer.register_post_import_hook(_on_module_loaded, module_name)
        return _REGISTRY


def shutdown() -> int:
    """回滚全部补丁并清空全局状态，返回回滚数量。

    导入后钩子留在 wrapt 里不注销：回调只读当前注册表，注册表为空时什么也不做，
    下次 bootstrap 也不必重复注册。
    """
    global _REGISTRY
    with _LOCK:
        count = _REGISTRY.revert_all() if _REGISTRY is not None else 0
        _REGISTRY = None
        return count
