"""校验层：两阶段提交（全部 spec 校验通过才允许 apply）。

借鉴 pluggy register：先构造并校验全部单元，任何一项失败都不改变状态。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ._manifest import PatchManifest
from ._registry import Registry


@dataclass
class ValidationResult:
    ok: bool = True
    problems: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"ok": self.ok, "problems": list(self.problems)}


def validate_manifest(manifest: PatchManifest, *, owner: str = "") -> ValidationResult:
    """只读校验清单，不修改任何状态。owner 给定时一并校验归属是否匹配。"""
    problems = Registry(manifest, owner=owner).validate()
    return ValidationResult(ok=not problems, problems=problems)


def validate_all(manifests: list[PatchManifest], *, owner: str = "") -> list[ValidationResult]:
    """批量校验，owner 透传给每个清单。"""
    return [validate_manifest(m, owner=owner) for m in manifests]
