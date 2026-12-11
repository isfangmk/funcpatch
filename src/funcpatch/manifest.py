"""补丁清单：funcpatch 的一等交付物。

清单描述「替换哪个符号、用什么实现、基于哪一版基线」：
- units：按值部署的替换单元，携带基线指纹
- unit.references：替代实现引用的其它符号，逐个声明是「随清单替换」还是
  「按引用校验」；按引用校验的符号带基线指纹，目标环境漂移则拒绝应用
- uncertainties：静态分析盲区

清单可序列化为 JSON，可审计、可 review；运行时状态不进入清单。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from .analysis import Uncertainty
from .exceptions import ValidationError
from .sources import PROPERTY_KINDS

SCHEMA_VERSION = 2

REPLACE = "replace"  # 引用的是本清单里的另一个替换单元
VERIFY = "verify"  # 引用的是目标环境里的符号，按基线指纹校验


def claim_key(target: str, kind: str) -> str:
    """目标的占用键：property 的 get/set/delete 各算一个目标，其余按目标本身。"""
    return f"{target}#{kind}" if kind in PROPERTY_KINDS else target


@dataclass(frozen=True)
class Reference:
    """替代实现引用的一个符号。"""

    target: str  # "module:attr.path"；kind 为 module 时是模块名
    kind: str
    mode: str = VERIFY
    name: str = ""  # 替代实现里绑定的名字；经属性访问时为空
    base_fingerprint: str = ""  # 为空表示不校验源码


@dataclass(frozen=True)
class PatchUnit:
    """一个替换单元。"""

    target: str  # "module:attr.path"
    kind: str
    payload: str  # 替代实现源码（可独立 exec）
    base_fingerprint: str  # 基线实现的源码指纹
    references: tuple[Reference, ...] = ()

    @property
    def module(self) -> str:
        return self.target.partition(":")[0]

    @property
    def path(self) -> str:
        return self.target.partition(":")[2]

    @property
    def top_level(self) -> bool:
        return "." not in self.path


@dataclass(frozen=True)
class PatchManifest:
    """一份补丁清单，整体属于一个 owner。"""

    owner: str = ""
    units: tuple[PatchUnit, ...] = ()
    uncertainties: tuple[Uncertainty, ...] = ()
    base_commit: str = ""
    head_commit: str = ""
    schema_version: int = SCHEMA_VERSION

    def unit_for(self, target: str) -> PatchUnit | None:
        for unit in self.units:
            if unit.target == target:
                return unit
        return None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PatchManifest:
        try:
            return cls(
                owner=data.get("owner", ""),
                units=tuple(
                    PatchUnit(
                        target=u["target"],
                        kind=u["kind"],
                        payload=u["payload"],
                        base_fingerprint=u["base_fingerprint"],
                        references=tuple(Reference(**r) for r in u.get("references", [])),
                    )
                    for u in data.get("units", [])
                ),
                uncertainties=tuple(Uncertainty(**u) for u in data.get("uncertainties", [])),
                base_commit=data.get("base_commit", ""),
                head_commit=data.get("head_commit", ""),
                schema_version=data.get("schema_version", SCHEMA_VERSION),
            )
        except (KeyError, TypeError) as exc:
            raise ValidationError(f"清单结构不合法：{exc}") from exc

    def merged_with(self, other: PatchManifest) -> PatchManifest:
        """合并两份同 owner 的清单；同一目标出现两次时拒绝，不猜谁对。

        property 的 getter 与 setter 共用一个 target 但可分别替换，按占用键判定。
        """
        if self.owner != other.owner:
            raise ValidationError(f"不能合并不同 owner 的清单：{self.owner!r} 与 {other.owner!r}")
        clash = {claim_key(u.target, u.kind) for u in self.units} & {
            claim_key(u.target, u.kind) for u in other.units
        }
        if clash:
            raise ValidationError(f"目标在多份清单中重复：{sorted(clash)}")
        return PatchManifest(
            owner=self.owner,
            units=(*self.units, *other.units),
            uncertainties=(*self.uncertainties, *other.uncertainties),
            base_commit=self.base_commit or other.base_commit,
            head_commit=self.head_commit or other.head_commit,
        )
