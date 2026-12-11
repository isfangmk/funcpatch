"""funcpatch — 主分支零改动的函数实现替换框架。

一份补丁清单一个 owner：同一目标在进程内只由一份清单生效。
"""

from __future__ import annotations

from .analysis import Uncertainty, analyze
from .config import Selection, load_selection, parse_enabled
from .declare import manifest_from_functions, patch
from .exceptions import (
    ConflictError,
    FuncpatchError,
    GenerationError,
    PatchRejectedError,
    TargetNotFoundError,
    ValidationError,
)
from .fingerprint import fingerprint
from .generator import generate_manifest, module_name
from .loader import bootstrap, discover_manifests, get_registry, shutdown
from .manifest import REPLACE, VERIFY, PatchManifest, PatchUnit, Reference
from .registry import Registry, claim_key, claims_snapshot, clear_claim
from .validation import ValidationResult, validate_manifest

__version__ = "2.1.0"

__all__ = [
    # 声明与清单
    "patch",
    "manifest_from_functions",
    "generate_manifest",
    "PatchManifest",
    "PatchUnit",
    "Reference",
    "REPLACE",
    "VERIFY",
    "Uncertainty",
    "analyze",
    "fingerprint",
    "module_name",
    # 运行时
    "Registry",
    "claim_key",
    "claims_snapshot",
    "clear_claim",
    "ValidationResult",
    "validate_manifest",
    # 部署
    "Selection",
    "load_selection",
    "parse_enabled",
    "bootstrap",
    "shutdown",
    "get_registry",
    "discover_manifests",
    # 异常
    "FuncpatchError",
    "PatchRejectedError",
    "TargetNotFoundError",
    "ConflictError",
    "ValidationError",
    "GenerationError",
]
