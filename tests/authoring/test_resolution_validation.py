"""符号解析与清单静态校验的边界行为。"""

from __future__ import annotations

import sys

import pytest

from funcpatch import (
    PatchManifest,
    PatchUnit,
    Reference,
    TargetNotFoundError,
    Uncertainty,
    validate_manifest,
)
from funcpatch.resolve import (
    classify_raw,
    detect_target_kind,
    implementation_object,
    resolve_reference,
    resolve_target,
    source_of_object,
    split_target,
)


class _Sample:
    pass


def _helper() -> int:
    return 1


def _method(cls: type) -> int:
    return 1


def _getter(self: object) -> int:
    return 1


def _setter(self: object, value: object) -> None:
    pass


def _deleter(self: object) -> None:
    pass


def test_split_and_resolve_target_errors():
    assert split_target("pkg.mod:Thing.method") == ("pkg.mod", "Thing.method")
    for bad in (
        "no_colon",
        ":x",
        "x:",
        "x:.hidden",
        "x:trail.",
        "pkg..mod:x",
        "pkg.mod:bad-name",
        "pkg.mod:1x",
        "pkg.mod:X..Y",
        "pkg.mod:x:",
        " pkg.mod:x",
    ):
        with pytest.raises(ValueError, match="module:attr"):
            split_target(bad)
    with pytest.raises(TargetNotFoundError, match="目标不存在"):
        resolve_target("builtins:no_such_symbol_xyz")
    with pytest.raises(TargetNotFoundError, match="目标不存在"):
        resolve_target("builtins:len.missing")
    with pytest.raises(TargetNotFoundError, match="目标模块无法导入"):
        resolve_target("no_such_module_xyz:thing")


def test_classify_and_implementation_helpers():
    module = sys.modules[__name__]
    sample_property = property(_getter, _setter, _deleter)

    assert classify_raw(classmethod(_method)) == "classmethod"
    assert classify_raw(staticmethod(_helper)) == "staticmethod"
    assert classify_raw(sample_property) == "property_get"
    assert classify_raw(_Sample) == "class"
    assert classify_raw(module) == "module"
    assert classify_raw(_helper) == "function"
    assert classify_raw(42) == "value"

    assert implementation_object(classmethod(_method), "function") is _method
    assert implementation_object(sample_property, "property_get") is _getter
    assert implementation_object(sample_property, "property_set") is _setter
    assert implementation_object(sample_property, "property_delete") is _deleter
    assert implementation_object(sample_property, "function") is _getter
    assert implementation_object(42, "function") == 42
    assert source_of_object(None) is None
    assert source_of_object(len) is None


def test_resolve_reference_handles_modules_symbols_values_and_errors(lab):
    lab.write(
        "resolve_core",
        """
        CONSTANT = 7

        class Box:
            @property
            def size(self):
                return 1

        def helper():
            return 1
        """,
    )
    module = lab.load("resolve_core")

    assert detect_target_kind("resolve_core:Box") == "class"
    assert detect_target_kind("resolve_core:Box.size") == "property_get"
    assert detect_target_kind("resolve_core:helper") == "function"
    assert detect_target_kind("resolve_core:CONSTANT") == "value"

    obj, source = resolve_reference(
        Reference(target="resolve_core", kind="module", mode="verify"),
        need_source=False,
    )
    assert obj is module
    assert source is None

    obj, source = resolve_reference(
        Reference(
            target="resolve_core:CONSTANT",
            kind="value",
            mode="verify",
            base_fingerprint="fp",
        ),
        need_source=True,
    )
    assert obj == 7
    assert source is not None and "CONSTANT = 7" in source

    obj, source = resolve_reference(
        Reference(
            target="resolve_core:helper",
            kind="function",
            mode="verify",
            base_fingerprint="fp",
        ),
        need_source=True,
    )
    assert callable(obj)
    assert source is not None and "def helper" in source

    with pytest.raises(TargetNotFoundError, match="引用目标为空"):
        resolve_reference(Reference(target="", kind="function", mode="verify"), need_source=False)
    with pytest.raises(TargetNotFoundError, match="引用模块无法导入"):
        resolve_reference(
            Reference(target="no_such_module_xyz:x", kind="function", mode="verify"),
            need_source=False,
        )
    with pytest.raises(TargetNotFoundError, match="引用目标不存在"):
        resolve_reference(
            Reference(target="resolve_core:missing", kind="function", mode="verify"),
            need_source=False,
        )


def test_validation_reports_reference_and_uncertainty_problems():
    unit = PatchUnit(
        target="m:f",
        kind="function",
        payload="def f():\n    return 1\n",
        base_fingerprint="fp",
        references=(
            Reference(target="", kind="function", mode="verify", name="x"),
            Reference(target="m:g", kind="", mode="bogus", name="g"),
            Reference(target="m:ghost", kind="function", mode="replace", name="g"),
        ),
    )
    manifest = PatchManifest(
        owner="o",
        units=(unit,),
        uncertainties=(
            Uncertainty(kind="eval", site="m:f", policy="reject"),
            Uncertainty(kind="getattr", site="m:f", policy="unknown"),
        ),
    )

    result = validate_manifest(manifest)
    assert result.ok is False
    text = "\n".join(result.problems)
    assert "引用目标为空" in text
    assert "未知引用模式" in text
    assert "引用种类为空" in text
    assert "替换引用目标不在清单内" in text
    assert "盲区策略为 reject" in text
    assert "未知盲区策略" in text


def test_validation_rejects_conflicting_kinds_for_same_target():
    payload = "def value(*args):\n    return 1\n"
    mixed_property = PatchManifest(
        owner="o",
        units=(
            PatchUnit(
                target="m:Card.size",
                kind="property_get",
                payload=payload,
                base_fingerprint="fp",
            ),
            PatchUnit(
                target="m:Card.size",
                kind="function",
                payload=payload,
                base_fingerprint="fp",
            ),
        ),
    )
    result = validate_manifest(mixed_property)
    assert result.ok is False
    assert any("property 各部分不能与非 property 单元混用" in item for item in result.problems)

    mixed_method = PatchManifest(
        owner="o",
        units=(
            PatchUnit(
                target="m:Card.size",
                kind="function",
                payload=payload,
                base_fingerprint="fp",
            ),
            PatchUnit(
                target="m:Card.size",
                kind="classmethod",
                payload=payload,
                base_fingerprint="fp",
            ),
        ),
    )
    result = validate_manifest(mixed_method)
    assert result.ok is False
    assert any("同一目标不能声明多种替换种类" in item for item in result.problems)

    property_parts = PatchManifest(
        owner="o",
        units=(
            PatchUnit(
                target="m:Card.size",
                kind="property_get",
                payload=payload,
                base_fingerprint="fp",
            ),
            PatchUnit(
                target="m:Card.size",
                kind="property_set",
                payload=payload,
                base_fingerprint="fp",
            ),
        ),
    )
    assert validate_manifest(property_parts).ok is True
