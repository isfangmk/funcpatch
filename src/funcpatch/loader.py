"""部署引导：清单发现、owner 选择与导入后钩子。"""

from __future__ import annotations

import importlib
import importlib.metadata
import logging
import pkgutil
import sys
from collections.abc import Iterable

import wrapt

from .config import Selection, load_selection
from .manifest import PatchManifest
from .registry import Registry

logger = logging.getLogger("funcpatch.loader")

PACKAGE = "funcpatch.manifests"
ENTRY_POINT_GROUP = "funcpatch.manifests"

_REGISTRY: Registry | None = None
# 进程内已注册过导入后钩子的模块名；wrapt 的钩子常驻，不需要也没有注销接口。
_HOOKED_MODULES: set[str] = set()


def _resolve_manifest(value: object) -> PatchManifest | None:
    if isinstance(value, PatchManifest):
        return value
    if callable(value):
        result = value()
        if isinstance(result, PatchManifest):
            return result
    return None


def discover_manifests() -> list[PatchManifest]:
    """从 entry point 与包 ``funcpatch.manifests`` 发现清单。"""
    found: list[PatchManifest] = []
    seen_ids: set[int] = set()

    def add(manifest: PatchManifest) -> None:
        # 包重导出会让同一清单实例同时出现在包与子模块命名空间，按对象身份去重。
        identity = id(manifest)
        if identity not in seen_ids:
            seen_ids.add(identity)
            found.append(manifest)

    try:
        entry_points = importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
    except Exception as exc:  # pragma: no cover - 环境异常
        logger.warning("读取 entry point 失败：%s", exc)
        entry_points = []
    for entry_point in entry_points:
        name = getattr(entry_point, "name", "?")
        try:
            manifest = _resolve_manifest(entry_point.load())
        except Exception as exc:
            logger.warning("加载清单 entry point %s 失败：%s", name, exc)
            continue
        if manifest is None:
            logger.warning("清单 entry point %s 未返回 PatchManifest", name)
            continue
        add(manifest)

    try:
        package = importlib.import_module(PACKAGE)
    except ModuleNotFoundError:
        package = None
    except Exception as exc:
        logger.warning("导入清单包 %s 失败：%s", PACKAGE, exc)
        package = None
    if package is not None:
        modules = [package]
        package_path = getattr(package, "__path__", None)
        if package_path is not None:
            for info in pkgutil.iter_modules(package_path, f"{package.__name__}."):
                try:
                    modules.append(importlib.import_module(info.name))
                except Exception as exc:
                    logger.warning("导入清单模块 %s 失败：%s", info.name, exc)
        for module in modules:
            namespace = getattr(module, "__dict__", {})
            for value in namespace.values():
                if isinstance(value, PatchManifest):
                    add(value)
    return found


def _on_import(module: object) -> None:
    registry = _REGISTRY
    if registry is None:
        return
    name = getattr(module, "__name__", "")
    if not name:
        return
    try:
        registry.apply({name})
    except Exception:
        logger.exception("导入后应用补丁失败：%s", name)


def bootstrap(
    manifests: Iterable[PatchManifest] | None = None,
    selection: Selection | None = None,
) -> Registry:
    """按部署选择清单，注册导入后钩子；重复调用幂等。"""
    global _REGISTRY
    if _REGISTRY is not None:
        return _REGISTRY
    chosen_selection = selection if selection is not None else load_selection()
    candidates = list(manifests) if manifests is not None else discover_manifests()
    selected = [manifest for manifest in candidates if chosen_selection.selects(manifest.owner)]
    logger.info(
        "bootstrap owner=%r enabled=%s 清单=%d 命中=%d",
        chosen_selection.owner,
        chosen_selection.enabled,
        len(candidates),
        len(selected),
    )
    if selected:
        merged = selected[0]
        for manifest in selected[1:]:
            merged = merged.merged_with(manifest)
        registry = Registry(merged, selected_owner=chosen_selection.owner, strict=False)
    else:
        registry = Registry(
            PatchManifest(owner=chosen_selection.owner), selected_owner="", strict=False
        )

    _REGISTRY = registry
    if selected:
        modules = {unit.module for unit in registry.manifest.units}
        loaded = {name for name in modules if name in sys.modules}
        if loaded:
            registry.apply(loaded)
        for name in sorted(modules - loaded):
            if name not in _HOOKED_MODULES:
                wrapt.register_post_import_hook(_on_import, name)
                _HOOKED_MODULES.add(name)
    return registry


def get_registry() -> Registry | None:
    return _REGISTRY


def shutdown() -> int:
    """回滚全部补丁并清空全局注册表。"""
    global _REGISTRY
    registry = _REGISTRY
    _REGISTRY = None
    if registry is None:
        return 0
    return registry.revert_all()


__all__ = [
    "PACKAGE",
    "bootstrap",
    "discover_manifests",
    "get_registry",
    "shutdown",
]
