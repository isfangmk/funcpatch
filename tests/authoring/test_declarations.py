"""声明式 @patch、模块清单收集与成员类型替换。"""

from __future__ import annotations

import asyncio

import pytest

from funcpatch import (
    PatchManifest,
    TargetNotFoundError,
    ValidationError,
    patch,
)
from tests.harness import declared_manifest, strict_registry


def test_patch_rejects_invalid_declarations():
    for target in (
        "missing-colon",
        ":tail",
        "head:",
        "pkg..mod:fn",
        "pkg.mod:bad-name",
        "pkg.mod:1x",
        "pkg.mod:a..b",
        "pkg.mod:fn:",
    ):
        with pytest.raises(ValueError, match="module:attr"):
            patch(target, owner="o")
    with pytest.raises(ValueError, match="owner"):
        patch("mod:fn", owner="")
    with pytest.raises(ValueError, match="未知 kind"):
        patch("mod:fn", owner="o", kind="unknown")


def test_manifest_bundles_local_helpers_and_records_references(lab):
    lab.write(
        "decl_core",
        """
        RATE = 3

        def scale(x):
            return x * RATE

        def total(x):
            return scale(x) + 1
        """,
    )
    lab.write(
        "decl_plugin",
        """
        import math
        from funcpatch import patch

        FACTOR = 2

        def bump(x):
            return math.floor(x) + FACTOR

        @patch("decl_core:total", owner="north")
        def total(x):
            return bump(scale(x))
        """,
    )
    core = lab.load("decl_core")
    plugin = lab.load("decl_plugin")
    manifest = declared_manifest(plugin)

    assert manifest.owner == "north"
    assert len(manifest.units) == 1
    unit = manifest.units[0]
    assert unit.target == "decl_core:total"
    assert "FACTOR = 2" in unit.payload
    assert "def bump(x):" in unit.payload
    assert unit.payload.rstrip().endswith("return bump(scale(x))")
    refs = {(ref.target, ref.kind, ref.mode, ref.name) for ref in unit.references}
    assert ("math", "module", "verify", "math") in refs
    assert ("decl_core:scale", "function", "verify", "scale") in refs
    scale_ref = next(ref for ref in unit.references if ref.target == "decl_core:scale")
    assert scale_ref.base_fingerprint

    assert core.total(2) == 7
    registry = strict_registry(manifest)
    assert registry.apply()
    assert core.total(2) == 8
    assert registry.apply() is True
    assert registry.revert_all() == 1
    assert core.total(2) == 7


def test_manifest_owner_selection_and_declaration_conflicts(lab):
    lab.write("owner_core", "def calc(x):\n    return x + 1\n\ndef bonus(x):\n    return x\n")
    lab.write(
        "owner_plugin",
        """
        from funcpatch import patch

        @patch("owner_core:calc", owner="alpha")
        def calc(x):
            return x * 2

        @patch("owner_core:bonus", owner="beta")
        def bonus(x):
            return x + 5
        """,
    )
    lab.load("owner_core")
    plugin = lab.load("owner_plugin")
    with pytest.raises(ValidationError, match="多个 owner"):
        declared_manifest(plugin)
    alpha = declared_manifest(plugin, owner="alpha")
    beta = declared_manifest(plugin, owner="beta")
    assert [unit.target for unit in alpha.units] == ["owner_core:calc"]
    assert [unit.target for unit in beta.units] == ["owner_core:bonus"]

    lab.write(
        "duplicate_plugin",
        """
        from funcpatch import patch

        @patch("owner_core:calc", owner="alpha")
        def calc_one(x):
            return x

        @patch("owner_core:calc", owner="alpha")
        def calc_two(x):
            return x + 1
        """,
    )
    duplicate = lab.load("duplicate_plugin")
    with pytest.raises(ValidationError, match="重复声明"):
        declared_manifest(duplicate)

    lab.write("empty_plugin", "")
    empty = lab.load("empty_plugin")
    assert declared_manifest(empty, owner="none") == PatchManifest(owner="none")


def test_declared_class_and_async_members_apply_and_revert(lab):
    lab.write(
        "member_core",
        """
        class Account:
            def __init__(self):
                self._name = "base"

            @property
            def name(self):
                return self._name

            @name.setter
            def name(self, value):
                self._name = value

            @name.deleter
            def name(self):
                self._name = "deleted"

            @classmethod
            def kind(cls):
                return "core"

            @staticmethod
            def currency():
                return "USD"

        async def fetch(x):
            return x + 1
        """,
    )
    lab.write(
        "member_plugin",
        """
        from funcpatch import patch

        @patch("member_core:Account.name", owner="studio", kind="property_set")
        def set_name(self, value):
            self._name = value.upper()

        @patch("member_core:Account.name", owner="studio", kind="property_delete")
        def delete_name(self):
            self._name = "gone"

        @patch("member_core:Account.name", owner="studio", kind="property_get")
        def get_name(self):
            return f"[{self._name}]"

        @patch("member_core:Account.kind", owner="studio", kind="classmethod")
        def kind(cls):
            return f"patched-{cls.__name__}"

        @patch("member_core:Account.currency", owner="studio", kind="staticmethod")
        @staticmethod
        def currency():
            return "EUR"

        @patch("member_core:fetch", owner="studio")
        async def fetch(x):
            return x * 10
        """,
    )
    core = lab.load("member_core")
    plugin = lab.load("member_plugin")
    manifest = declared_manifest(plugin, owner="studio")
    assert {unit.kind for unit in manifest.units} == {
        "property_set",
        "property_delete",
        "property_get",
        "classmethod",
        "staticmethod",
        "function",
    }

    registry = strict_registry(manifest)
    assert registry.apply()
    account = core.Account()
    assert account.name == "[base]"
    account.name = "ada"
    assert account.name == "[ADA]"
    del account.name
    assert account.name == "[gone]"
    assert core.Account.kind() == "patched-Account"
    assert core.Account.currency() == "EUR"
    assert asyncio.run(core.fetch(4)) == 40
    assert isinstance(core.Account.__dict__["kind"], classmethod)
    assert isinstance(core.Account.__dict__["currency"], staticmethod)

    assert registry.revert_all() == 6
    reset = core.Account()
    assert reset.name == "base"
    reset.name = "bob"
    assert reset.name == "bob"
    del reset.name
    assert reset.name == "deleted"
    assert core.Account.kind() == "core"
    assert core.Account.currency() == "USD"
    assert asyncio.run(core.fetch(4)) == 5


def test_declaration_manifest_reports_missing_and_unreadable_sources(lab, monkeypatch):
    lab.write("decl_source_core", "def compute(x):\n    return x\n")
    lab.write(
        "decl_source_plugin",
        """
        from funcpatch import patch

        @patch("decl_source_core:compute", owner="o")
        def compute(x):
            return x + 1
        """,
    )
    lab.write(
        "decl_missing_target_plugin",
        """
        from funcpatch import patch

        @patch("no_such_module_xyz:compute", owner="o")
        def compute(x):
            return x
        """,
    )
    lab.load("decl_source_core")
    plugin = lab.load("decl_source_plugin")
    missing = lab.load("decl_missing_target_plugin")

    with pytest.raises(TargetNotFoundError, match="无法导入"):
        declared_manifest(missing)

    import funcpatch.declare as declare_module

    with monkeypatch.context() as patch_context:
        patch_context.setattr(declare_module, "source_of_object", lambda obj: None)
        with pytest.raises(ValidationError, match="无法读取替代实现源码"):
            declared_manifest(plugin)

    with monkeypatch.context() as patch_context:
        patch_context.setattr(declare_module, "source_for_target", lambda target, kind: None)
        with pytest.raises(TargetNotFoundError, match="目标源码不可读取"):
            declared_manifest(plugin)


def test_declaration_records_dynamic_and_unresolved_uncertainties(lab):
    lab.write("decl_unc_core", "def compute(x):\n    return x\n")
    lab.write(
        "decl_unc_plugin",
        """
        import os.path
        from math import *
        from funcpatch import patch
        import decl_unc_core

        @patch("decl_unc_core:compute", owner="o")
        def compute(x):
            return (
                getattr(x, "k")
                + os.path.join("a", "b")
                + ghost.value(x)
                + decl_unc_core.missing.value(x)
                + eval("1")
            )
        """,
    )
    lab.load("decl_unc_core")
    plugin = lab.load("decl_unc_plugin")
    manifest = declared_manifest(plugin)

    blind_spots = {(item.kind, item.site) for item in manifest.uncertainties}
    assert ("import_star", "import *") in blind_spots
    assert ("getattr", "decl_unc_plugin:compute") in blind_spots
    assert ("eval", "decl_unc_plugin:compute") in blind_spots
    assert ("unresolved", "decl_unc_core:compute: ghost") in blind_spots
    assert (
        "unresolved",
        "decl_unc_core:compute: decl_unc_core.missing.value",
    ) in blind_spots

    unit = manifest.units[0]
    external = next(ref for ref in unit.references if ref.target == "os:path.join")
    assert external.mode == "verify"
    assert external.base_fingerprint == ""
    module_ref = next(ref for ref in unit.references if ref.target == "decl_unc_core")
    assert module_ref.kind == "module"
    assert module_ref.name == "decl_unc_core"


def test_declared_class_methods_are_discovered_and_applied(lab):
    lab.write("class_scope_core", "def compute(x):\n    return x\n")
    lab.write(
        "class_scope_plugin",
        """
        from funcpatch import patch

        class PatchSet:
            @patch("class_scope_core:compute", owner="studio")
            @staticmethod
            def compute(x):
                return x * 4
        """,
    )
    core = lab.load("class_scope_core")
    plugin = lab.load("class_scope_plugin")
    manifest = declared_manifest(plugin, owner="studio")
    assert [unit.target for unit in manifest.units] == ["class_scope_core:compute"]
    assert manifest.units[0].kind == "function"

    registry = strict_registry(manifest)
    assert registry.apply()
    assert core.compute(3) == 12
    assert registry.revert_all() == 1
    assert core.compute(3) == 3


def test_declaration_helper_value_uncertainties_are_bundled(lab):
    lab.write("decl_value_core", "def compute(x):\n    return x\n")
    lab.write(
        "decl_value_plugin",
        """
        from funcpatch import patch

        def helper(x):
            return x + LIMIT

        LIMIT = len(str(getattr(helper, "marker", 1)))

        @patch("decl_value_core:compute", owner="o")
        def compute(x):
            return helper(x)
        """,
    )
    core = lab.load("decl_value_core")
    plugin = lab.load("decl_value_plugin")
    manifest = declared_manifest(plugin)
    unit = manifest.units[0]
    assert "def helper(x):" in unit.payload
    assert "LIMIT =" in unit.payload
    blind_spots = {(item.kind, item.site) for item in manifest.uncertainties}
    assert ("getattr", "decl_value_plugin:LIMIT") in blind_spots

    registry = strict_registry(manifest)
    assert registry.apply()
    assert core.compute(4) == 5
    assert registry.revert_all() == 1
    assert core.compute(4) == 4
