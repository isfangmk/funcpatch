"""funcpatch — 主分支零改动的函数实现替换框架。

以 PatchManifest 为一等交付物，稳定 symbol_id 作身份锚点，
静态依赖闭包 + 两阶段绑定解决递归/互调/依赖链问题。

一个目标函数，一次部署，只有一个 owner 生效。
"""

from __future__ import annotations

from . import audit, config, discovery, loader
from ._claims import claim_key, claims_snapshot, clear_claim
from ._closure import analyze_dependencies, transitive_closure
from ._generator import generate_manifest
from ._git import changed_files, module_name, read_blob
from ._hash import hash_source, source_hash
from ._manifest import (
    Dep,
    ExternalRef,
    PatchManifest,
    SymbolRename,
    SymbolUnit,
    TargetLocator,
    Uncertainty,
    make_symbol_id,
)
from ._plugin import manifest_from_functions, patch
from ._registry import Registry
from .audit import AuditReport
from .config import SelectionConfig, load_config, parse_enabled
from .exceptions import (
    ConflictError,
    DeprecatedTargetWarning,
    FunCPatchError,
    FunCPatchWarning,
    GenerationError,
    PatchRejectedError,
    PathResolutionError,
    TargetNotFoundError,
    ValidationError,
)
from .loader import bootstrap, get_registry, get_report, shutdown
from .validation import ValidationResult, validate_all, validate_manifest

__version__ = "1.0.0"

__all__ = [
    # 清单与生成
    "PatchManifest",
    "SymbolUnit",
    "TargetLocator",
    "ExternalRef",
    "Dep",
    "SymbolRename",
    "Uncertainty",
    "make_symbol_id",
    "generate_manifest",
    "analyze_dependencies",
    "transitive_closure",
    "changed_files",
    "read_blob",
    "module_name",
    # 运行时
    "Registry",
    "claim_key",
    "claims_snapshot",
    "clear_claim",
    # 配置 / 审计 / 校验 / 生命周期
    "SelectionConfig",
    "load_config",
    "parse_enabled",
    "AuditReport",
    "ValidationResult",
    "validate_manifest",
    "validate_all",
    "bootstrap",
    "shutdown",
    "get_registry",
    "get_report",
    "audit",
    "config",
    "discovery",
    "loader",
    # hash
    "hash_source",
    "source_hash",
    # 手动插件开发
    "patch",
    "manifest_from_functions",
    # 异常
    "FunCPatchError",
    "PatchRejectedError",
    "PathResolutionError",
    "TargetNotFoundError",
    "ConflictError",
    "ValidationError",
    "GenerationError",
    "FunCPatchWarning",
    "DeprecatedTargetWarning",
]
