"""清单数据模型、序列化、合并与源码指纹的契约。"""

from __future__ import annotations

import json

import pytest

from funcpatch import (
    PatchManifest,
    PatchUnit,
    Reference,
    Uncertainty,
    ValidationError,
    fingerprint,
)


def test_manifest_json_round_trip_and_lookup():
    reference = Reference(
        target="shop.core:rate",
        kind="function",
        mode="verify",
        name="rate",
        base_fingerprint="abc123def4567890",
    )
    unit_total = PatchUnit(
        target="shop.core:total",
        kind="function",
        payload="def total(x):\n    return x * 3\n",
        base_fingerprint="fp-total",
        references=(reference,),
    )
    unit_property = PatchUnit(
        target="shop.view:Card.cover",
        kind="property_get",
        payload="def cover(self):\n    return 1\n",
        base_fingerprint="fp-cover",
    )
    manifest = PatchManifest(
        owner="acme",
        units=(unit_total, unit_property),
        uncertainties=(Uncertainty(kind="eval", site="shop.core:total"),),
        base_commit="base-sha",
        head_commit="head-sha",
        schema_version=2,
    )

    encoded = json.dumps(manifest.to_dict(), ensure_ascii=False)
    restored = PatchManifest.from_dict(json.loads(encoded))

    assert restored == manifest
    assert restored.unit_for("shop.core:total") == unit_total
    assert restored.unit_for("shop.view:Card.cover", kind="property_get") == unit_property
    assert restored.unit_for("shop.view:Card.cover", kind="property_set") is None
    assert unit_total.module == "shop.core"
    assert unit_total.path == "total"
    assert unit_total.top_level is True
    assert unit_property.path == "Card.cover"
    assert unit_property.top_level is False

    malformed = PatchUnit(
        target="not-a-target", kind="function", payload="x = 1\n", base_fingerprint="fp"
    )
    assert malformed.module == "not-a-target"
    assert malformed.path == ""
    assert malformed.top_level is True


@pytest.mark.parametrize(
    ("factory", "fragment"),
    [
        (lambda: PatchManifest.from_dict([]), "对象"),
        (lambda: PatchManifest.from_dict({"owner": 12}), "字符串"),
        (lambda: PatchManifest.from_dict({"schema_version": "1"}), "整数"),
        (lambda: PatchManifest.from_dict({"schema_version": True}), "整数"),
        (lambda: PatchManifest.from_dict({"schema_version": 0}), "整数"),
        (lambda: PatchManifest.from_dict({"units": {}}), "数组"),
        (lambda: PatchManifest.from_dict({"uncertainties": "bad"}), "数组"),
        (lambda: PatchUnit.from_dict([]), "对象"),
        (lambda: PatchUnit.from_dict({"target": "m:f"}), "字符串"),
        (
            lambda: PatchUnit.from_dict(
                {
                    "target": "m:f",
                    "kind": "function",
                    "payload": "x = 1\n",
                    "base_fingerprint": "fp",
                    "references": "bad",
                }
            ),
            "数组",
        ),
        (lambda: Reference.from_dict([]), "对象"),
        (
            lambda: Reference.from_dict(
                {"target": "m:f", "kind": "function", "mode": "verify", "name": 1}
            ),
            "字段类型错误",
        ),
        (lambda: Uncertainty.from_dict([]), "对象"),
        (lambda: Uncertainty.from_dict({"kind": "eval", "site": "m:f", "policy": 3}), "字符串"),
    ],
)
def test_model_parsers_reject_invalid_shapes(factory, fragment):
    with pytest.raises(ValidationError, match=fragment):
        factory()


def test_merge_combines_units_and_deduplicates_uncertainties():
    shared_uncertainty = Uncertainty(kind="import_star", site="shop.util")
    unit_a = PatchUnit(
        target="shop.a:first",
        kind="function",
        payload="def first():\n    return 1\n",
        base_fingerprint="a",
    )
    unit_b = PatchUnit(
        target="shop.b:second",
        kind="function",
        payload="def second():\n    return 2\n",
        base_fingerprint="b",
    )
    first = PatchManifest(
        owner="tenant",
        units=(unit_a,),
        uncertainties=(shared_uncertainty,),
        base_commit="base",
        head_commit="",
        schema_version=1,
    )
    second = PatchManifest(
        owner="tenant",
        units=(unit_b,),
        uncertainties=(shared_uncertainty, Uncertainty(kind="getattr", site="shop.b:second")),
        base_commit="",
        head_commit="head",
        schema_version=3,
    )

    merged = first.merged_with(second)

    assert [unit.target for unit in merged.units] == ["shop.a:first", "shop.b:second"]
    assert [item.kind for item in merged.uncertainties] == ["import_star", "getattr"]
    assert merged.base_commit == "base"
    assert merged.head_commit == "head"
    assert merged.schema_version == 3

    with pytest.raises(ValidationError, match="不同 owner"):
        first.merged_with(PatchManifest(owner="other"))
    with pytest.raises(ValidationError, match="重复"):
        first.merged_with(PatchManifest(owner="tenant", units=(unit_a,)))


def test_fingerprint_ignores_presentation_but_tracks_behavior():
    documented = '''def total(values):
    """返回总和。"""
    return sum(values)
'''
    reformatted = """def total(
    values,
):
    # 实现相同，仅换排版与注释
    return sum(values)
"""
    changed = "def total(values):\n    return sum(values) + 1\n"

    assert fingerprint(documented) == fingerprint(reformatted)
    assert fingerprint(documented) != fingerprint(changed)

    invalid_a = "def broken(:\n    pass\n"
    invalid_b = "def other(:\n    pass\n"
    assert fingerprint(invalid_a) == fingerprint(invalid_a)
    assert fingerprint(invalid_a) != fingerprint(invalid_b)
