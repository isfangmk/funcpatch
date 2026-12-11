"""清单校验：只读，不导入目标模块，可在 CI 里对清单做静态体检。"""

from __future__ import annotations

from dataclasses import dataclass, field

from .manifest import PatchManifest
from .registry import Registry


@dataclass
class ValidationResult:
    ok: bool = True
    problems: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {"ok": self.ok, "problems": list(self.problems)}


def validate_manifest(manifest: PatchManifest, *, owner: str = "") -> ValidationResult:
    """静态校验清单自身；owner 给定时一并校验归属是否命中。"""
    problems = Registry(manifest, selected_owner=owner).check()
    return ValidationResult(ok=not problems, problems=problems)
