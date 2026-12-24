"""清单的只读静态校验。"""

from __future__ import annotations

from dataclasses import dataclass, field

from .manifest import REFERENCE_MODES, UNCERTAINTY_POLICIES, PatchManifest
from .resolve import split_target

_PROPERTY_KINDS = frozenset({"property_get", "property_set", "property_delete"})
_PATCHABLE_KINDS = frozenset({"function", "classmethod", "staticmethod"}) | _PROPERTY_KINDS


@dataclass
class ValidationResult:
    ok: bool
    problems: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {"ok": self.ok, "problems": list(self.problems)}


def validate_manifest(manifest: PatchManifest, *, owner: str = "") -> ValidationResult:
    problems: list[str] = []
    if not manifest.owner:
        problems.append("清单缺少 owner")
    if owner and manifest.owner != owner:
        problems.append(f"owner 未命中：清单 owner={manifest.owner!r}，期望 {owner!r}")

    seen: set[tuple[str, str]] = set()
    kinds_by_target: dict[str, set[str]] = {}
    unit_keys = {(unit.target, unit.kind) for unit in manifest.units}
    for unit in manifest.units:
        try:
            split_target(unit.target)
        except ValueError:
            problems.append(f"目标格式不合法：{unit.target!r}")
        if unit.kind not in _PATCHABLE_KINDS:
            problems.append(f"未知替换种类：{unit.target} [{unit.kind}]")
        key = (unit.target, unit.kind)
        if key in seen:
            problems.append(f"清单内重复目标：{unit.target} [{unit.kind}]")
        seen.add(key)
        kinds_by_target.setdefault(unit.target, set()).add(unit.kind)
        if not unit.payload.strip():
            problems.append(f"替代实现为空：{unit.target}")
        else:
            try:
                compile(unit.payload, f"<funcpatch:{unit.target}>", "exec", dont_inherit=True)
            except SyntaxError as exc:
                problems.append(f"替代实现语法错误：{unit.target}（{exc.msg}）")
        if not unit.base_fingerprint:
            problems.append(f"缺少基线指纹：{unit.target}")
        for ref in unit.references:
            if not ref.target:
                problems.append(f"引用目标为空：{unit.target}")
            if ref.mode not in REFERENCE_MODES:
                problems.append(f"未知引用模式：{unit.target} -> {ref.target} [{ref.mode}]")
            if not ref.kind:
                problems.append(f"引用种类为空：{unit.target} -> {ref.target}")
            if (
                ref.mode == "replace"
                and ref.target
                and ref.kind
                and (ref.target, ref.kind) not in unit_keys
            ):
                problems.append(
                    f"替换引用目标不在清单内：{unit.target} -> {ref.target} [{ref.kind}]"
                )

    for target, target_kinds in kinds_by_target.items():
        property_kinds = target_kinds & _PROPERTY_KINDS
        if property_kinds and target_kinds - _PROPERTY_KINDS:
            problems.append(f"{target}: property 各部分不能与非 property 单元混用")
        elif len(target_kinds) > 1 and not property_kinds:
            problems.append(f"{target}: 同一目标不能声明多种替换种类")

    for item in manifest.uncertainties:
        if item.policy not in UNCERTAINTY_POLICIES:
            problems.append(f"未知盲区策略：{item.kind} @ {item.site} [{item.policy}]")
        if item.policy == "reject":
            problems.append(f"盲区策略为 reject：{item.kind} @ {item.site}")

    return ValidationResult(ok=not problems, problems=problems)
