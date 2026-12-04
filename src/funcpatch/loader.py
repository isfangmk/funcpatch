"""引导层：幂等 bootstrap / shutdown，wrapt post-import-hook 桥接。

补丁清单可在模块导入前注册 hook，目标模块首次导入时自动应用。
"""

from __future__ import annotations

import logging
import threading

import wrapt.importer

from ._manifest import PatchManifest
from ._registry import Registry
from .audit import AuditReport
from .config import SelectionConfig, load_config

logger = logging.getLogger("funcpatch.loader")

_REGISTRY: Registry | None = None
_REPORT: AuditReport | None = None
_HOOKS: dict[str, object] = {}
_LOCK = threading.RLock()


def get_registry() -> Registry | None:
    return _REGISTRY


def get_report() -> AuditReport | None:
    return _REPORT


def _dispatch_module_loaded(module: object) -> None:
    """稳定 hook 回调：始终读取当前 Registry，不闭包捕获旧实例。"""
    reg = _REGISTRY
    if reg is None or not reg.manifest.units:
        return
    module_name = getattr(module, "__name__", "")
    targets = {u.locator.target for u in reg.manifest.units if u.locator.module == module_name}
    if not targets:
        return
    try:
        reg.apply(targets)
    except Exception as exc:
        logger.error("模块 %s 的补丁应用失败：%s", module_name, exc)


def bootstrap(
    manifests: list[PatchManifest] | None = None,
    config: SelectionConfig | None = None,
) -> Registry:
    """初始化并注册延迟 hook（幂等）。"""
    global _REGISTRY, _REPORT
    with _LOCK:
        if _REGISTRY is not None:
            return _REGISTRY
        cfg = config or load_config()
        # 多个清单合并：只保留选中 owner 的单元，避免不同客户的补丁互相污染。
        selected_owner = cfg.default_owner
        units: list = []
        externals: list = []
        renames: list = []
        uncertainties: list = []
        for m in manifests or []:
            if selected_owner and m.owner and m.owner != selected_owner:
                logger.warning("跳过 owner=%s 的清单（当前选中 %s）", m.owner, selected_owner)
                continue
            units.extend(m.units)
            externals.extend(m.externals)
            renames.extend(m.renames)
            uncertainties.extend(m.uncertainties)
        manifest = PatchManifest(
            owner=selected_owner,
            units=tuple(units),
            externals=tuple(externals),
            renames=tuple(renames),
            uncertainties=tuple(uncertainties),
        )
        _REPORT = AuditReport()
        _REGISTRY = Registry(manifest, owner=cfg.default_owner, _audit=_REPORT)
        if cfg.enabled:
            for module_name in {u.locator.module for u in units}:
                if module_name in _HOOKS:
                    loaded = sys_modules_get(module_name)
                    if loaded is not None:
                        _dispatch_module_loaded(loaded)
                    continue
                wrapt.importer.register_post_import_hook(_dispatch_module_loaded, module_name)
                _HOOKS[module_name] = _dispatch_module_loaded
        return _REGISTRY


def sys_modules_get(name: str) -> object | None:
    import sys

    return sys.modules.get(name)


def shutdown() -> int:
    """回滚全部补丁并清空全局状态。"""
    global _REGISTRY, _REPORT
    with _LOCK:
        count = _REGISTRY.revert_all() if _REGISTRY is not None else 0
        _REGISTRY = None
        _REPORT = None
        # 注销遗留的导入钩子：否则 shutdown 后禁用状态下导入目标仍会被打补丁。
        # wrapt 未提供公开的移除接口，直接清理其内部钩子表。
        hooks = getattr(wrapt.importer, "_post_import_hooks", None)
        if isinstance(hooks, dict):
            for module_name, callback in _HOOKS.items():
                entries = hooks.get(module_name)
                if entries is None:
                    continue
                entries[:] = [e for e in entries if e is not callback]
                if not entries:
                    hooks.pop(module_name, None)
        _HOOKS.clear()
        return count
