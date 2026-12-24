"""从 git 范围生成清单：差异识别、引用归属、部署与回滚。"""

from __future__ import annotations

import asyncio
import textwrap

import pytest

from funcpatch import GenerationError, Uncertainty, generate_manifest, module_name
from tests.harness import GitRepo, strict_registry


def test_generate_manifest_from_mixed_git_range_and_apply_to_baseline(lab):
    repo = GitRepo(lab.root / "warehouse_repo")
    rules_base = """
    TARIFF = 2

    def multiply(value):
        return value * TARIFF
    """
    rules_head = """
    TARIFF = 3

    def multiply(value):
        return value * TARIFF
    """
    core_base = """
    from inventory import rules
    from inventory.rules import multiply

    class Basket:
        @staticmethod
        def label():
            return "base"

        @property
        def size(self):
            return 1

        @size.setter
        def size(self, value):
            self._size = value

        def describe(self):
            return self.label()

    async def load(item):
        return item

    def compute(value):
        return multiply(value) + 1

    def untouched(value):
        return value
    """
    core_head = """
    from inventory import rules
    from inventory.rules import multiply

    class Basket:
        @staticmethod
        def label():
            return "head"

        @property
        def size(self):
            return 2

        @size.setter
        def size(self, value):
            self._size = value * 2

        def describe(self):
            return self.label() + "!"

    async def load(item):
        return item * 2

    def added_helper(value):
        return multiply(value) + 10

    def compute(value):
        return added_helper(rules.multiply(value)) * 2

    def untouched(value):
        return value
    """
    repo.write("inventory/__init__.py", "")
    repo.write("inventory/rules.py", rules_base)
    repo.write("inventory/core.py", core_base)
    base_sha = repo.commit("base")
    repo.write("inventory/rules.py", rules_head)
    repo.write("inventory/core.py", core_head)
    head_sha = repo.commit("head")

    manifest = generate_manifest(repo.path, "HEAD~1", "HEAD", owner="warehouse")

    assert manifest.owner == "warehouse"
    assert manifest.base_commit == base_sha
    assert manifest.head_commit == head_sha
    pairs = {(unit.target, unit.kind) for unit in manifest.units}
    assert pairs == {
        ("inventory.core:Basket.label", "staticmethod"),
        ("inventory.core:Basket.size", "property_get"),
        ("inventory.core:Basket.size", "property_set"),
        ("inventory.core:Basket.describe", "function"),
        ("inventory.core:load", "function"),
        ("inventory.core:compute", "function"),
    }
    assert (
        Uncertainty(kind="value_changed", site="inventory.rules:TARIFF") in manifest.uncertainties
    )

    compute_unit = manifest.unit_for("inventory.core:compute")
    assert compute_unit is not None
    assert compute_unit.payload.startswith("def added_helper(value):")
    assert "def compute(value):" in compute_unit.payload
    reference_keys = {(ref.target, ref.kind, ref.mode, ref.name) for ref in compute_unit.references}
    assert ("inventory.rules", "module", "verify", "rules") in reference_keys
    multiply_refs = [
        ref for ref in compute_unit.references if ref.target == "inventory.rules:multiply"
    ]
    assert {ref.name for ref in multiply_refs} == {"", "multiply"}
    assert all(ref.mode == "verify" and ref.base_fingerprint for ref in multiply_refs)

    lab.write("inventory.rules", rules_base)
    lab.write("inventory.core", core_base)
    core = lab.load("inventory.core")

    registry = strict_registry(manifest)
    assert registry.apply()
    assert core.compute(2) == 36
    assert core.Basket.label() == "head"
    basket = core.Basket()
    assert basket.size == 2
    basket.size = 5
    assert basket._size == 10
    assert basket.describe() == "head!"
    assert asyncio.run(core.load(3)) == 6

    assert registry.revert_all() == 6
    assert core.compute(2) == 5
    assert core.Basket.label() == "base"
    restored = core.Basket()
    assert restored.size == 1
    restored.size = 7
    assert restored._size == 7
    assert restored.describe() == "base"
    assert asyncio.run(core.load(3)) == 3


def test_generated_references_cover_imports_and_uncertainties(lab):
    repo = GitRepo(lab.root / "reference_repo")
    repo.write("app/__init__.py", "")
    repo.write("app/rules.py", "def scale(x):\n    return x * 10\n")
    repo.write("app/core.py", "def compute(x):\n    return x\n")
    repo.commit("base")
    repo.write(
        "app/core.py",
        """
        import os
        import app.rules as rules
        from app.rules import scale
        from . import rules as local_rules

        def compute(x):
            return (
                rules.scale(scale(x))
                + len(os.name)
                + mystery(x)
                + getattr(x, "k")
                + eval("1")
            )
        """,
    )
    repo.commit("head")

    manifest = generate_manifest(repo.path, "HEAD~1", "HEAD", owner="cust")
    unit = manifest.unit_for("app.core:compute")
    assert unit is not None
    refs = {(ref.target, ref.kind, ref.mode, ref.name) for ref in unit.references}
    assert ("app.rules", "module", "verify", "rules") in refs
    assert ("os", "module", "verify", "os") in refs
    scale_refs = [ref for ref in unit.references if ref.target == "app.rules:scale"]
    assert {ref.name for ref in scale_refs} == {"scale", ""}
    assert all(ref.kind == "function" and ref.base_fingerprint for ref in scale_refs)

    blind_spots = {(item.kind, item.site) for item in manifest.uncertainties}
    assert ("unresolved", "app.core:compute: mystery") in blind_spots
    assert ("getattr", "app.core:compute") in blind_spots
    assert ("eval", "app.core:compute") in blind_spots


def test_changed_dependencies_become_replace_references(lab):
    repo = GitRepo(lab.root / "replace_repo")
    base_math = """
    def double(x):
        return x * 2

    def quadruple(x):
        return double(x) * 2
    """
    head_math = """
    def double(x):
        return x * 3

    def quadruple(x):
        return double(x) * 4
    """
    repo.write("lib/__init__.py", "")
    repo.write("lib/mathx.py", base_math)
    repo.commit("base")
    repo.write("lib/mathx.py", head_math)
    repo.commit("head")

    manifest = generate_manifest(repo.path, "HEAD~1", "HEAD", owner="math")
    quadruple = manifest.unit_for("lib.mathx:quadruple")
    assert quadruple is not None
    replace_refs = [
        ref
        for ref in quadruple.references
        if ref.target == "lib.mathx:double" and ref.mode == "replace"
    ]
    assert len(replace_refs) == 1
    assert replace_refs[0].name == "double"
    assert replace_refs[0].base_fingerprint == ""

    lab.write("lib.mathx", base_math)
    module = lab.load("lib.mathx")
    registry = strict_registry(manifest)
    assert registry.apply()
    assert module.double(2) == 6
    assert module.quadruple(2) == 24
    assert registry.revert_all() == 2
    assert module.double(2) == 4
    assert module.quadruple(2) == 8


def test_changed_dependency_class_is_bundled_into_caller(lab):
    repo = GitRepo(lab.root / "bundle_repo")
    base = """
    class Service:
        def build(self):
            return 1

    def compute():
        return Service().build()
    """
    head = """
    class Service:
        def build(self):
            return 2

    def compute():
        return Service().build() + 1
    """
    repo.write("bundle_core.py", base)
    repo.commit("base")
    repo.write("bundle_core.py", head)
    repo.commit("head")

    manifest = generate_manifest(repo.path, "HEAD~1", "HEAD", owner="bundle")
    compute_unit = manifest.unit_for("bundle_core:compute")
    assert compute_unit is not None
    assert compute_unit.payload.startswith("class Service:")
    assert compute_unit.references == ()

    lab.write("bundle_core", base)
    core = lab.load("bundle_core")
    registry = strict_registry(manifest)
    assert registry.apply()
    assert core.compute() == 3
    assert core.Service().build() == 2
    assert registry.revert_all() == 2
    assert core.compute() == 1
    assert core.Service().build() == 1


def test_cross_module_changed_definitions_are_bundled_from_head(lab):
    repo = GitRepo(lab.root / "cross_bundle_repo")
    models_base = """
    from enum import Enum


    class Box:
        def label(self):
            return "head"


    class ErrorCode(str, Enum):
        BAD = "BAD"


    DEFAULT = "base"
    """
    models_head = """
    from enum import Enum
    from typing import Generic, TypeVar

    UP = TypeVar("UP")


    class Box(Generic[UP]):
        def label(self):
            return "head"


    class ErrorCode(str, Enum):
        BAD = "BAD"
        NEW = "NEW"


    DEFAULT = "head"


    def added():
        return "+new"
    """
    service_base = """
    from lib.models import Box, DEFAULT, ErrorCode


    def describe(value: Box) -> str:
        return value.label()


    def code() -> str:
        return ErrorCode.BAD.value
    """
    service_head = """
    from typing import TypeVar

    from lib.models import Box, DEFAULT, ErrorCode, added
    from lib.models import added as extra_helper

    UP = TypeVar("UP")


    def describe(value: Box[UP]) -> str:
        return value.label() + DEFAULT + added() + extra_helper()


    def code() -> str:
        return ErrorCode.NEW.value
    """
    repo.write("lib/__init__.py", "")
    repo.write("lib/models.py", models_base)
    repo.write("lib/service.py", service_base)
    repo.commit("base")
    repo.write("lib/models.py", models_head)
    repo.write("lib/service.py", service_head)
    repo.commit("head")

    manifest = generate_manifest(repo.path, "HEAD~1", "HEAD", owner="cross")
    assert {unit.target for unit in manifest.units} == {
        "lib.service:describe",
        "lib.service:code",
    }
    describe = manifest.unit_for("lib.service:describe")
    code_unit = manifest.unit_for("lib.service:code")
    assert describe is not None and code_unit is not None
    for marker in (
        "class Box(Generic[UP]):",
        'UP = TypeVar("UP")',
        'DEFAULT = "head"',
        "def added():",
        "extra_helper = added",
    ):
        assert marker in describe.payload
    assert "class ErrorCode(str, Enum):" in code_unit.payload
    assert 'NEW = "NEW"' in code_unit.payload
    assert not any(
        ref.target.startswith("lib.models:") for unit in manifest.units for ref in unit.references
    )
    assert any(
        ref.target == "typing:TypeVar" and ref.name == "TypeVar"
        for unit in manifest.units
        for ref in unit.references
    )
    assert Uncertainty(kind="value_changed", site="lib.models:DEFAULT") in manifest.uncertainties

    lab.write("lib.models", models_base)
    lab.write("lib.service", service_base)
    models = lab.load("lib.models")
    service = lab.load("lib.service")
    registry = strict_registry(manifest)
    assert registry.apply()
    assert service.describe(models.Box()) == "headhead+new+new"
    assert service.code() == "NEW"
    assert registry.revert_all() == 2
    assert service.describe(models.Box()) == "head"
    assert service.code() == "BAD"


def test_renamed_file_and_generation_error_paths(lab, tmp_path, monkeypatch):
    repo = GitRepo(tmp_path / "rename_repo")
    repo.write("oldpkg/__init__.py", "")
    repo.write("oldpkg/ops.py", "def compute(x):\n    return x + 1\n")
    repo.commit("base")
    repo.rename("oldpkg/ops.py", "newpkg/ops.py")
    repo.write("newpkg/__init__.py", "")
    repo.write("newpkg/ops.py", "def compute(x):\n    return x * 7\n")
    repo.commit("head")

    manifest = generate_manifest(repo.path, "HEAD~1", "HEAD", owner="mover")
    assert [unit.target for unit in manifest.units] == ["newpkg.ops:compute"]

    with pytest.raises(GenerationError, match="owner"):
        generate_manifest(repo.path, "HEAD~1", "HEAD", owner="")
    with pytest.raises(GenerationError, match="相同"):
        generate_manifest(repo.path, "HEAD", "HEAD", owner="o")
    plain = tmp_path / "plain_dir"
    plain.mkdir()
    # 测试临时目录位于当前 git 仓库内，阻止 git 向上查找仓库。
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    with pytest.raises(GenerationError, match="git "):
        generate_manifest(plain, "HEAD~1", "HEAD", owner="o")

    assert module_name("pkg/sub/mod.py") == "pkg.sub.mod"
    assert module_name("src/tool.py") == "tool"
    assert module_name("src/__init__.py") == ""
    assert module_name("tests/test_a.py") == ""
    assert module_name("pkg/test/data.py") == ""
    assert module_name("pkg/not-valid.py") == ""
    assert module_name("README.md") == ""


def test_generated_references_resolve_submodule_chains_and_namespace_packages(lab):
    repo = GitRepo(lab.root / "ns_repo")
    helper_source = "def helper(x):\n    return x + 1\n"
    app_base = """
    import ns_probe.mod as mod
    from ns_probe import mod as from_mod


    def run(x):
        return x
    """
    app_head = """
    import ns_probe.mod as mod
    from ns_probe import mod as from_mod


    def run(x):
        return mod.helper(x) + from_mod.helper(x)
    """
    repo.write("ns_probe/mod.py", helper_source)
    repo.write("ns_probe/app.py", app_base)
    repo.commit("base")
    repo.write("ns_probe/app.py", app_head)
    repo.commit("head")

    manifest = generate_manifest(repo.path, "HEAD~1", "HEAD", owner="ns")
    unit = manifest.unit_for("ns_probe.app:run")
    assert unit is not None
    refs = {(ref.target, ref.kind, ref.mode, ref.name) for ref in unit.references}
    assert ("ns_probe.mod", "module", "verify", "mod") in refs
    assert ("ns_probe.mod", "module", "verify", "from_mod") in refs
    assert ("ns_probe.mod:helper", "function", "verify", "") in refs
    assert ("ns_probe.mod:helper", "function", "verify", "from_mod") not in refs
    assert not any(item.kind == "unresolved" for item in manifest.uncertainties)

    ns_root = lab.root / "ns_probe"
    ns_root.mkdir()
    (ns_root / "mod.py").write_text(helper_source, encoding="utf-8", newline="\n")
    (ns_root / "app.py").write_text(
        textwrap.dedent(app_base).lstrip("\n"),
        encoding="utf-8",
        newline="\n",
    )
    app = lab.load("ns_probe.app")
    registry = strict_registry(manifest)
    assert registry.apply()
    assert app.run(3) == 8
    assert registry.revert_all() == 1
    assert app.run(3) == 3


def test_generator_supports_method_kind_changes_without_invalid_property_fallback(lab):
    repo = GitRepo(lab.root / "kind_repo")
    base = """
    class Box:
        def value(self):
            return 1

        def other(self):
            return 2

        @property
        def size(self):
            return 3
    """
    head = """
    class Box:
        @staticmethod
        def value():
            return 10

        @property
        def other(self):
            return 20

        @size.setter
        def size(self, value):
            self._size = value
    """
    repo.write("kind_probe/__init__.py", "")
    repo.write("kind_probe/mod.py", base)
    repo.commit("base")
    repo.write("kind_probe/mod.py", head)
    repo.commit("head")

    manifest = generate_manifest(repo.path, "HEAD~1", "HEAD", owner="kind")
    pairs = {(unit.target, unit.kind) for unit in manifest.units}
    assert pairs == {
        ("kind_probe.mod:Box.value", "staticmethod"),
        ("kind_probe.mod:Box.other", "property_get"),
    }
    value_unit = manifest.unit_for("kind_probe.mod:Box.value")
    other_unit = manifest.unit_for("kind_probe.mod:Box.other")
    assert value_unit is not None and "@staticmethod" not in value_unit.payload
    assert other_unit is not None and "@property" not in other_unit.payload

    lab.write("kind_probe.mod", base)
    module = lab.load("kind_probe.mod")
    registry = strict_registry(manifest)
    assert registry.apply()
    assert module.Box.value() == 10
    assert module.Box().other == 20
    assert module.Box().size == 3
    assert registry.revert_all() == 2
    assert module.Box().other() == 2


def test_module_chain_uses_replace_references_and_handles_kind_changes(lab):
    repo = GitRepo(lab.root / "chain_repo")
    core_base = """
    def helper(value):
        return value + 1

    class Box:
        def value(self):
            return 1
    """
    core_head = """
    def helper(value):
        return value + 10

    class Box:
        @staticmethod
        def value():
            return 10
    """
    app_base = """
    import chain_probe.core


    def run(value):
        return chain_probe.core.helper(value)
    """
    app_head = """
    import chain_probe.core


    def run(value):
        return chain_probe.core.helper(value) + chain_probe.core.Box.value()
    """
    repo.write("chain_probe/__init__.py", "")
    repo.write("chain_probe/core.py", core_base)
    repo.write("chain_probe/app.py", app_base)
    repo.commit("base")
    repo.write("chain_probe/core.py", core_head)
    repo.write("chain_probe/app.py", app_head)
    repo.commit("head")

    manifest = generate_manifest(repo.path, "HEAD~1", "HEAD", owner="chain")
    run_unit = manifest.unit_for("chain_probe.app:run")
    assert run_unit is not None
    refs = {(ref.target, ref.kind, ref.mode, ref.name) for ref in run_unit.references}
    assert ("chain_probe.core:helper", "function", "replace", "") in refs
    assert ("chain_probe.core:Box.value", "staticmethod", "replace", "") in refs

    lab.write("chain_probe.core", core_base)
    lab.write("chain_probe.app", app_base)
    app = lab.load("chain_probe.app")
    registry = strict_registry(manifest)
    assert registry.apply()
    assert app.run(2) == 22
    assert registry.revert_all() == 3
    assert app.run(2) == 3


def test_changed_class_through_module_chain_skips_unit(lab):
    repo = GitRepo(lab.root / "chain_class_repo")
    core_base = """
    class Box:
        def value(self):
            return 1
    """
    core_head = """
    class Box:
        def value(self):
            return 10
    """
    app_base = """
    import chain_class.core


    def run():
        return chain_class.core.Box().value()
    """
    app_head = """
    import chain_class.core


    def run():
        return chain_class.core.Box().value() + 1
    """
    repo.write("chain_class/__init__.py", "")
    repo.write("chain_class/core.py", core_base)
    repo.write("chain_class/app.py", app_base)
    repo.commit("base")
    repo.write("chain_class/core.py", core_head)
    repo.write("chain_class/app.py", app_head)
    repo.commit("head")

    manifest = generate_manifest(repo.path, "HEAD~1", "HEAD", owner="class-chain")
    assert manifest.unit_for("chain_class.app:run") is None
    assert manifest.unit_for("chain_class.core:Box.value") is not None
    assert (
        Uncertainty(kind="unsupported", site="chain_class.app:run: chain_class.core.Box")
        in manifest.uncertainties
    )


def test_generator_reports_structural_definition_changes_as_uncertainties(lab):
    repo = GitRepo(lab.root / "shape_repo")
    base = """
    class Base:
        pass

    class Old:
        pass

    class Box:
        ATTR_OLD = 1

        def keep(self):
            return 1

        def old(self):
            return 2

    def removed():
        return 3

    def changed():
        return 1
    """
    head = """
    class Base:
        pass

    class New:
        pass

    class Box(Base):
        EXTRA = 1

        def keep(self):
            return 1

        def added(self):
            return 4

        def old(self):
            return 20

    def added_helper():
        return 5

    def changed():
        return 2
    """
    repo.write("shape/__init__.py", "")
    repo.write("shape/mod.py", base)
    repo.commit("base")
    repo.write("shape/mod.py", head)
    repo.commit("head")

    manifest = generate_manifest(repo.path, "HEAD~1", "HEAD", owner="shape")
    assert {unit.target for unit in manifest.units} == {
        "shape.mod:Box.old",
        "shape.mod:changed",
    }
    blind_spots = {(item.kind, item.site) for item in manifest.uncertainties}
    assert {
        ("class_changed", "shape.mod:Box"),
        ("definition_added", "shape.mod:New"),
        ("definition_added", "shape.mod:Box.EXTRA"),
        ("definition_added", "shape.mod:Box.added"),
        ("definition_added", "shape.mod:added_helper"),
        ("definition_removed", "shape.mod:Old"),
        ("definition_removed", "shape.mod:Box.ATTR_OLD"),
        ("definition_removed", "shape.mod:removed"),
    } <= blind_spots


def test_units_depending_on_skipped_units_are_dropped(lab):
    repo = GitRepo(lab.root / "unsupported_repo")
    repo.write("lib/__init__.py", "")
    repo.write("lib/util.py", "X = 1\n")
    repo.write("lib/dep.py", "def helper():\n    return 1\n")
    repo.write(
        "lib/main.py",
        "from lib.dep import helper\n\n\ndef run():\n    return 1\n",
    )
    repo.commit("base")
    repo.write(
        "lib/dep.py",
        "from lib.util import missing\n\n\ndef helper():\n    return missing()\n",
    )
    repo.write(
        "lib/main.py",
        "from lib.dep import helper\n\n\ndef run():\n    return helper() + 1\n",
    )
    repo.commit("head")

    manifest = generate_manifest(repo.path, "HEAD~1", "HEAD", owner="skip")
    assert manifest.units == ()
    blind_spots = {(item.kind, item.site) for item in manifest.uncertainties}
    assert ("unsupported", "lib.util:missing") in blind_spots
    assert ("unsupported", "lib.main:run") in blind_spots
