"""部署选择、清单发现与 bootstrap/shutdown 生命周期。"""

from __future__ import annotations

import pytest

from funcpatch import (
    PatchManifest,
    PatchUnit,
    Selection,
    ValidationError,
    bootstrap,
    discover_manifests,
    fingerprint,
    get_registry,
    load_selection,
    parse_enabled,
    shutdown,
)
from tests.harness import declared_manifest, strict_registry


def test_selection_predicate_and_enabled_parser(caplog):
    assert Selection().selects("alpha") is False
    assert Selection(owner="alpha").selects("alpha") is True
    assert Selection(owner="alpha").selects("beta") is False
    assert Selection(owner="alpha").selects("") is False
    assert Selection(owner="alpha", enabled=False).selects("alpha") is False
    for value in ("1", "true", "TRUE", " yes ", "on"):
        assert parse_enabled(value) is True
    for value in ("0", "false", "off", "no", ""):
        assert parse_enabled(value) is False
    with caplog.at_level("WARNING", logger="funcpatch.config"):
        assert parse_enabled("sometimes") is False
    assert "无法识别" in caplog.text


def test_load_selection_reads_toml_and_environment(monkeypatch, tmp_path, caplog):
    monkeypatch.chdir(tmp_path)
    assert load_selection() == Selection(owner="", enabled=True)

    (tmp_path / "funcpatch.toml").write_text(
        '[funcpatch]\nowner = "from-file"\nenabled = false\n', encoding="utf-8"
    )
    assert load_selection() == Selection(owner="from-file", enabled=False)

    monkeypatch.setenv("FUNC_PATCH_OWNER", "from-env")
    monkeypatch.setenv("FUNC_PATCH_ENABLED", "true")
    assert load_selection() == Selection(owner="from-env", enabled=True)

    custom = tmp_path / "custom.toml"
    custom.write_text('[funcpatch]\nowner = "custom"\nenabled = "off"\n', encoding="utf-8")
    monkeypatch.setenv("FUNC_PATCH_CONFIG", str(custom))
    monkeypatch.delenv("FUNC_PATCH_OWNER")
    monkeypatch.delenv("FUNC_PATCH_ENABLED")
    assert load_selection() == Selection(owner="custom", enabled=False)

    broken = tmp_path / "broken.toml"
    broken.write_text("[funcpatch\n", encoding="utf-8")
    with caplog.at_level("ERROR", logger="funcpatch.config"):
        assert load_selection(broken) == Selection(owner="", enabled=True)
    assert "TL" in caplog.text or "TOML" in caplog.text

    scalar_section = tmp_path / "scalar.toml"
    scalar_section.write_text("funcpatch = 3\n", encoding="utf-8")
    assert load_selection(scalar_section) == Selection(owner="", enabled=True)


def test_bootstrap_applies_imported_and_later_modules_then_shutdown(lab):
    lab.write("boot_core", "def value():\n    return 1\n")
    lab.write(
        "boot_plugin",
        """
        from funcpatch import patch

        @patch("boot_core:value", owner="chosen")
        def value():
            return 2
        """,
    )
    lab.write("boot_late", "def value():\n    return 10\n")
    core = lab.load("boot_core")
    first_manifest = declared_manifest(lab.load("boot_plugin"))
    late_manifest = PatchManifest(
        owner="chosen",
        units=(
            PatchUnit(
                target="boot_late:value",
                kind="function",
                payload="def value():\n    return 20\n",
                base_fingerprint=fingerprint("def value():\n    return 10\n"),
            ),
        ),
    )
    assert core.value() == 1

    registry = bootstrap([first_manifest, late_manifest], Selection(owner="chosen"))
    assert get_registry() is registry
    assert core.value() == 2
    assert registry.applied_targets == ("boot_core:value",)

    late = lab.load("boot_late")
    assert late.value() == 20
    assert set(registry.applied_targets) == {"boot_core:value", "boot_late:value"}
    assert bootstrap([first_manifest, late_manifest], Selection(owner="chosen")) is registry

    assert shutdown() == 2
    assert get_registry() is None
    assert core.value() == 1
    assert late.value() == 10
    assert shutdown() == 0


def test_bootstrap_fail_safe_and_same_owner_merge(lab):
    lab.write("boot_safe", "def value():\n    return 1\n")
    lab.write(
        "boot_safe_plugin",
        """
        from funcpatch import patch

        @patch("boot_safe:value", owner="tenant")
        def value():
            return 9
        """,
    )
    safe = lab.load("boot_safe")
    manifest = declared_manifest(lab.load("boot_safe_plugin"))

    skipped = bootstrap([manifest], Selection(owner="other"))
    assert skipped.applied_targets == ()
    assert safe.value() == 1
    assert shutdown() == 0

    lab.write("boot_merge_a", "def one():\n    return 1\n")
    lab.write("boot_merge_b", "def two():\n    return 2\n")
    lab.write(
        "boot_merge_plugin",
        """
        from funcpatch import patch

        @patch("boot_merge_a:one", owner="same")
        def one():
            return 10

        @patch("boot_merge_b:two", owner="same")
        def two():
            return 20
        """,
    )
    module_a = lab.load("boot_merge_a")
    module_b = lab.load("boot_merge_b")
    merged_source = declared_manifest(lab.load("boot_merge_plugin"), owner="same")
    first = PatchManifest(owner="same", units=merged_source.units[:1])
    second = PatchManifest(owner="same", units=merged_source.units[1:])
    registry = bootstrap([first, second], Selection(owner="same"))
    assert set(registry.applied_targets) == {"boot_merge_a:one", "boot_merge_b:two"}
    assert module_a.one() == 10
    assert module_b.two() == 20
    assert shutdown() == 2
    assert module_a.one() == 1
    assert module_b.two() == 2

    duplicate = PatchManifest(owner="same", units=(merged_source.units[0],))
    with pytest.raises(ValidationError, match="重复"):
        bootstrap([duplicate, duplicate], Selection(owner="same"))


def test_discover_manifests_from_package_and_entry_points(lab, monkeypatch, caplog):
    import funcpatch.loader as loader

    manifest_pkg = PatchManifest(owner="pkg-owner")
    lab.write(
        "sample_manifests.part_a",
        """
        from funcpatch import PatchManifest

        manifest = PatchManifest(owner="pkg-owner")
        """,
    )
    lab.write("sample_manifests.broken", "raise RuntimeError('import failed')\n")
    monkeypatch.setattr(loader, "PACKAGE", "sample_manifests")

    entry_manifest = PatchManifest(owner="ep-owner")

    class _GoodEntry:
        name = "good"

        def load(self):
            return lambda: entry_manifest

    class _BrokenEntry:
        name = "broken"

        def load(self):
            raise RuntimeError("entry failed")

    class _NoneEntry:
        name = "none"

        def load(self):
            return lambda: object()

    monkeypatch.setattr(
        loader.importlib.metadata,
        "entry_points",
        lambda group: [_BrokenEntry(), _NoneEntry(), _GoodEntry()],
    )
    with caplog.at_level("WARNING", logger="funcpatch.loader"):
        found = discover_manifests()
    assert {item.owner for item in found} == {"pkg-owner", "ep-owner"}
    assert manifest_pkg in found
    assert entry_manifest in found
    assert "broken" in caplog.text
    assert "import failed" in caplog.text
    assert "none" in caplog.text
    assert "未返回 PatchManifest" in caplog.text
    assert get_registry() is None

    assert loader._resolve_manifest(manifest_pkg) is manifest_pkg
    assert loader._resolve_manifest(lambda: manifest_pkg) is manifest_pkg
    assert loader._resolve_manifest(lambda: object()) is None


def test_discover_manifests_deduplicates_reexported_instances(lab, monkeypatch):
    import funcpatch.loader as loader

    lab.write(
        "dedup_manifests.part",
        """
        from funcpatch import PatchManifest

        manifest = PatchManifest(owner="dedup")
        """,
    )
    (lab.root / "dedup_manifests" / "__init__.py").write_text(
        "from .part import manifest\n", encoding="utf-8", newline="\n"
    )
    monkeypatch.setattr(loader, "PACKAGE", "dedup_manifests")
    monkeypatch.setattr(loader.importlib.metadata, "entry_points", lambda group: [])
    found = discover_manifests()
    assert len(found) == 1
    assert found[0].owner == "dedup"


def test_bootstrap_registers_post_import_hook_once(lab, monkeypatch):
    import funcpatch.loader as loader

    lab.write("hook_late", "def value():\n    return 1\n")
    manifest = PatchManifest(
        owner="hook",
        units=(
            PatchUnit(
                target="hook_late:value",
                kind="function",
                payload="def value():\n    return 2\n",
                base_fingerprint=fingerprint("def value():\n    return 1\n"),
            ),
        ),
    )
    calls: list[str] = []
    monkeypatch.setattr(
        loader.wrapt, "register_post_import_hook", lambda fn, name: calls.append(name)
    )
    first = bootstrap([manifest], Selection(owner="hook"))
    assert calls == ["hook_late"]
    assert shutdown() == 0

    second = bootstrap([manifest], Selection(owner="hook"))
    assert calls == ["hook_late"]
    assert second is not first
    assert shutdown() == 0


def test_registry_check_returns_validation_problems(lab):
    manifest = PatchManifest(owner="", units=())
    registry = strict_registry(manifest)
    problems = registry.check()
    assert any("owner" in problem for problem in problems)
