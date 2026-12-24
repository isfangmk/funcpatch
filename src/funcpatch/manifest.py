"""补丁清单的数据模型、JSON 往返与合并规则。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .exceptions import ValidationError

REPLACE = "replace"
VERIFY = "verify"

REFERENCE_MODES = frozenset({REPLACE, VERIFY})
UNCERTAINTY_POLICIES = frozenset({"note", "reject"})


def _require_mapping(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValidationError(f"清单结构不合法：{label} 必须是对象")
    return value


def _require_list(value: Any, label: str) -> list[Any]:
    if not isinstance(value, list):
        raise ValidationError(f"清单结构不合法：{label} 必须是数组")
    return value


def _require_str(data: dict[str, Any], key: str, label: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise ValidationError(f"清单结构不合法：{label}.{key} 必须是字符串")
    return value


@dataclass(frozen=True)
class Reference:
    """替代实现里的一个外部引用及其归属。"""

    target: str
    kind: str
    mode: str
    name: str = ""
    base_fingerprint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "kind": self.kind,
            "mode": self.mode,
            "name": self.name,
            "base_fingerprint": self.base_fingerprint,
        }

    @classmethod
    def from_dict(cls, data: Any) -> Reference:
        raw = _require_mapping(data, "reference")
        for key in ("target", "kind", "mode"):
            _require_str(raw, key, "reference")
        name = raw.get("name", "")
        fingerprint = raw.get("base_fingerprint", "")
        if not isinstance(name, str) or not isinstance(fingerprint, str):
            raise ValidationError("清单结构不合法：reference 字段类型错误")
        return cls(
            target=raw["target"],
            kind=raw["kind"],
            mode=raw["mode"],
            name=name,
            base_fingerprint=fingerprint,
        )


@dataclass(frozen=True)
class Uncertainty:
    """静态分析无法锚定的盲区记录。"""

    kind: str
    site: str
    policy: str = "note"

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "site": self.site, "policy": self.policy}

    @classmethod
    def from_dict(cls, data: Any) -> Uncertainty:
        raw = _require_mapping(data, "uncertainty")
        for key in ("kind", "site"):
            _require_str(raw, key, "uncertainty")
        policy = raw.get("policy", "note")
        if not isinstance(policy, str):
            raise ValidationError("清单结构不合法：uncertainty.policy 必须是字符串")
        return cls(kind=raw["kind"], site=raw["site"], policy=policy)


@dataclass(frozen=True)
class PatchUnit:
    """一个替换单元：目标符号、种类、替代实现源码与基线指纹。"""

    target: str
    kind: str
    payload: str
    base_fingerprint: str
    references: tuple[Reference, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "references",
            tuple(Reference.from_dict(r) if isinstance(r, dict) else r for r in self.references),
        )

    @property
    def module(self) -> str:
        return self.target.split(":", 1)[0]

    @property
    def path(self) -> str:
        return self.target.split(":", 1)[1] if ":" in self.target else ""

    @property
    def top_level(self) -> bool:
        return "." not in self.path

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "kind": self.kind,
            "payload": self.payload,
            "base_fingerprint": self.base_fingerprint,
            "references": [ref.to_dict() for ref in self.references],
        }

    @classmethod
    def from_dict(cls, data: Any) -> PatchUnit:
        raw = _require_mapping(data, "unit")
        for key in ("target", "kind", "payload", "base_fingerprint"):
            _require_str(raw, key, "unit")
        refs = _require_list(raw.get("references", []), "unit.references")
        return cls(
            target=raw["target"],
            kind=raw["kind"],
            payload=raw["payload"],
            base_fingerprint=raw["base_fingerprint"],
            references=tuple(Reference.from_dict(item) for item in refs),
        )


@dataclass(frozen=True)
class PatchManifest:
    """可序列化、可审计的补丁交付物。"""

    owner: str = ""
    units: tuple[PatchUnit, ...] = field(default_factory=tuple)
    uncertainties: tuple[Uncertainty, ...] = field(default_factory=tuple)
    base_commit: str = ""
    head_commit: str = ""
    schema_version: int = 1

    def __post_init__(self) -> None:
        object.__setattr__(self, "units", tuple(self.units))
        object.__setattr__(self, "uncertainties", tuple(self.uncertainties))

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "owner": self.owner,
            "base_commit": self.base_commit,
            "head_commit": self.head_commit,
            "units": [unit.to_dict() for unit in self.units],
            "uncertainties": [item.to_dict() for item in self.uncertainties],
        }

    @classmethod
    def from_dict(cls, data: Any) -> PatchManifest:
        raw = _require_mapping(data, "manifest")
        owner = raw.get("owner", "")
        base_commit = raw.get("base_commit", "")
        head_commit = raw.get("head_commit", "")
        version = raw.get("schema_version", 1)
        if (
            not isinstance(owner, str)
            or not isinstance(base_commit, str)
            or not isinstance(head_commit, str)
        ):
            raise ValidationError("清单结构不合法：字符串字段类型错误")
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise ValidationError("清单结构不合法：schema_version 必须是正整数")
        units = _require_list(raw.get("units", []), "units")
        uncertainties = _require_list(raw.get("uncertainties", []), "uncertainties")
        return cls(
            owner=owner,
            units=tuple(PatchUnit.from_dict(item) for item in units),
            uncertainties=tuple(Uncertainty.from_dict(item) for item in uncertainties),
            base_commit=base_commit,
            head_commit=head_commit,
            schema_version=version,
        )

    def unit_for(self, target: str, *, kind: str | None = None) -> PatchUnit | None:
        """按目标查找单元；同一目标有多个 property 部分时可再按 kind 过滤。"""
        for unit in self.units:
            if unit.target == target and (kind is None or unit.kind == kind):
                return unit
        return None

    def merged_with(self, other: PatchManifest) -> PatchManifest:
        """合并同一 owner 的清单；同一目标同一位置重复出现时拒绝。"""
        if self.owner != other.owner:
            raise ValidationError(f"不能合并不同 owner 的清单：{self.owner!r} 与 {other.owner!r}")
        merged = list(self.units)
        seen = {(unit.target, unit.kind) for unit in merged}
        for unit in other.units:
            key = (unit.target, unit.kind)
            if key in seen:
                raise ValidationError(f"合并清单出现重复目标：{unit.target} [{unit.kind}]")
            seen.add(key)
            merged.append(unit)
        uncertainties = list(self.uncertainties)
        known = {(item.kind, item.site, item.policy) for item in uncertainties}
        for item in other.uncertainties:
            key = (item.kind, item.site, item.policy)
            if key not in known:
                known.add(key)
                uncertainties.append(item)
        return PatchManifest(
            owner=self.owner,
            units=tuple(merged),
            uncertainties=tuple(uncertainties),
            base_commit=self.base_commit or other.base_commit,
            head_commit=self.head_commit or other.head_commit,
            schema_version=max(self.schema_version, other.schema_version),
        )
