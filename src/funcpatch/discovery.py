"""补丁发现：目录扫描 + entry point 双支持，失败可见。

导入失败会让该来源的补丁全部消失，必须记录而非静默跳过。
"""

from __future__ import annotations

import importlib
import importlib.metadata
import logging
import pkgutil

from ._manifest import PatchManifest

logger = logging.getLogger("funcpatch.discovery")

ENTRY_POINT_GROUP = "funcpatch.patches"
_DISCOVERY_FAILURES: list[dict[str, str]] = []


def discovery_failures() -> list[dict[str, str]]:
    return [dict(f) for f in _DISCOVERY_FAILURES]


def reset_discovery_failures() -> None:
    _DISCOVERY_FAILURES.clear()


def _record(module: str, reason: str) -> None:
    logger.warning("补丁模块 %s 导入失败：%s", module, reason)
    _DISCOVERY_FAILURES.append({"source": module, "reason": reason})


def discover_from_directory(
    package: str = "funcpatch.patches", recursive: bool = False
) -> list[PatchManifest]:
    """扫描包目录下的模块，收集 PatchManifest。"""
    result: list[PatchManifest] = []
    # 包不存在是合法用法（插件全走 entry point）；但 __init__.py 自身抛出其它
    # 异常时不能让整次发现中断，必须记录后继续。
    try:
        pkg = importlib.import_module(package)
    except ModuleNotFoundError:
        return result
    except Exception as exc:
        _record(package, f"{type(exc).__name__}: {exc}")
        return result

    names = [package]
    paths = getattr(pkg, "__path__", None)
    if paths is not None:
        if recursive:
            names.extend(info.name for info in pkgutil.walk_packages(paths, prefix=f"{package}."))
        else:
            names.extend(f"{package}.{i.name}" for i in pkgutil.iter_modules(paths) if not i.ispkg)

    for name in names:
        try:
            module = importlib.import_module(name)
        except Exception as exc:
            _record(name, f"{type(exc).__name__}: {exc}")
            continue
        for _key, value in vars(module).items():
            if isinstance(value, PatchManifest):
                result.append(value)
    return result


def discover_from_entry_points(group: str = ENTRY_POINT_GROUP) -> list[PatchManifest]:
    """从 entry point 发现补丁包。"""
    result: list[PatchManifest] = []
    try:
        eps = importlib.metadata.entry_points(group=group)
    except TypeError:
        eps = importlib.metadata.entry_points().get(group, ())  # type: ignore[assignment]
    for ep in eps:
        try:
            obj = ep.load()
        except Exception as exc:
            _record(f"entrypoint:{ep.name}", f"{type(exc).__name__}: {exc}")
            continue
        if callable(obj) and not isinstance(obj, PatchManifest):
            try:
                obj = obj()
            except Exception as exc:
                _record(f"entrypoint:{ep.name}", f"{type(exc).__name__}: {exc}")
                continue
        if isinstance(obj, PatchManifest):
            result.append(obj)
        elif isinstance(obj, (list, tuple)):
            result.extend(x for x in obj if isinstance(x, PatchManifest))
    return result


def discover_all(recursive: bool = False) -> list[PatchManifest]:
    """双发现合并去重：同一对象按身份去重，保留首次出现顺序。"""
    result = discover_from_directory(recursive=recursive)
    result.extend(discover_from_entry_points())
    # 目录与 entry point 可能暴露同一个 PatchManifest 实例；按 id 去重避免
    # 下游应用时同一个目标被重复部署。用 set 仅做成员判断，顺序由 result 决定。
    seen: set[int] = set()
    deduped: list[PatchManifest] = []
    for manifest in result:
        key = id(manifest)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(manifest)
    return deduped
