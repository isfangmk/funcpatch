"""funcpatch — 不修改源码的函数实现替换框架。

一份补丁清单对应一个 owner；同一目标在进程内只由一份清单生效。
"""

from __future__ import annotations

from .analysis import Analysis, analyze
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
from .manifest import REPLACE, VERIFY, PatchManifest, PatchUnit, Reference, Uncertainty
from .registry import Registry, claim_key, claims_snapshot, clear_claim
from .validation import ValidationResult, validate_manifest

__version__ = "1.1.1"

__all__ = [
    "Analysis",
    "analyze",
    "fingerprint",
    "module_name",
    "patch",
    "manifest_from_functions",
    "generate_manifest",
    "PatchManifest",
    "PatchUnit",
    "Reference",
    "REPLACE",
    "VERIFY",
    "Uncertainty",
    "Registry",
    "claim_key",
    "claims_snapshot",
    "clear_claim",
    "ValidationResult",
    "validate_manifest",
    "Selection",
    "load_selection",
    "parse_enabled",
    "bootstrap",
    "discover_manifests",
    "get_registry",
    "shutdown",
    "FuncpatchError",
    "PatchRejectedError",
    "TargetNotFoundError",
    "ConflictError",
    "ValidationError",
    "GenerationError",
]
