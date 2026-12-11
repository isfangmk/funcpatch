"""声明式补丁：应用、回滚、基线校验、单一生效。"""

from __future__ import annotations

import pytest
from conftest import applied, load, manifest_of, write

from funcpatch import (
    ConflictError,
    PatchRejectedError,
    Registry,
    claims_snapshot,
    manifest_from_functions,
    patch,
    validate_manifest,
)


def test_replace_function(workspace):
    write(workspace, "target", "def compute(x):\n    return x + 1\n")
    write(
        workspace,
        "plugin",
        "from funcpatch import patch\n\n"
        "@patch('target:compute', owner='a')\n"
        "def compute(x):\n    return x * 2\n",
    )
    target, plugin = load("target"), load("plugin")
    registry = applied(manifest_of(plugin))
    assert registry.check() == []
    assert registry.apply() is True
    assert target.compute(21) == 42
    assert registry.is_applied("target:compute")
    assert registry.revert_all() == 1
    assert target.compute(21) == 22
    assert not registry.is_applied("target:compute")


def test_reuse_original(workspace):
    write(workspace, "target", "def compute(x):\n    return x + 1\n")
    write(
        workspace,
        "plugin",
        "from funcpatch import patch\n\n"
        "@patch('target:compute', owner='a')\n"
        "def compute(x):\n    return __funcpatch_original__(x) + 100\n",
    )
    target, plugin = load("target"), load("plugin")
    registry = applied(manifest_of(plugin))
    assert registry.apply()
    assert target.compute(1) == 102
    registry.revert_all()
    assert target.compute(1) == 2


def test_baseline_drift_rejected(workspace):
    write(workspace, "target", "def compute(x):\n    return x + 1\n")
    write(
        workspace,
        "plugin",
        "from funcpatch import patch\n\n"
        "@patch('target:compute', owner='a')\n"
        "def compute(x):\n    return x * 2\n",
    )
    target, plugin = load("target"), load("plugin")
    manifest = manifest_of(plugin)
    # 部署环境的目标与生成清单时的基线不同
    write(workspace, "target", "def compute(x):\n    return x + 2\n")
    target = load("target")
    registry = applied(manifest)
    with pytest.raises(PatchRejectedError, match="基线漂移"):
        registry.apply()
    assert target.compute(1) == 3
    assert claims_snapshot() == {}


def test_docstring_and_format_change_keep_fingerprint(workspace):
    """docstring、注释、缩进变化不改变语义，不应让补丁被拒。"""
    write(workspace, "target", "def compute(x):\n    return x + 1\n")
    write(
        workspace,
        "plugin",
        "from funcpatch import patch\n\n"
        "@patch('target:compute', owner='a')\n"
        "def compute(x):\n    return x * 2\n",
    )
    target, plugin = load("target"), load("plugin")
    manifest = manifest_of(plugin)
    write(
        workspace,
        "target",
        'def compute(x):\n    """新增的文档。"""\n    # 注释\n    return  x + 1\n',
    )
    target = load("target")
    registry = applied(manifest)
    assert registry.apply()
    assert target.compute(3) == 6


def test_async_function(workspace):
    write(workspace, "target", "async def fetch(x):\n    return x + 1\n")
    write(
        workspace,
        "plugin",
        "from funcpatch import patch\n\n"
        "@patch('target:fetch', owner='a')\n"
        "async def fetch(x):\n    return x * 3\n",
    )
    import asyncio

    target, plugin = load("target"), load("plugin")
    registry = applied(manifest_of(plugin))
    assert registry.apply()
    assert asyncio.run(target.fetch(2)) == 6
    assert asyncio.iscoroutinefunction(target.fetch)


def test_classmethod_staticmethod_property(workspace):
    write(
        workspace,
        "target",
        "class Settings:\n"
        "    def __init__(self):\n        self._theme = 'default'\n\n"
        "    @property\n    def theme(self):\n        return self._theme\n\n"
        "    @theme.setter\n    def theme(self, value):\n        self._theme = value\n\n"
        "    @classmethod\n    def who(cls):\n        return 'core'\n\n"
        "    @staticmethod\n    def static():\n        return 'core-static'\n",
    )
    write(
        workspace,
        "plugin",
        "from funcpatch import patch\n\n"
        "@patch('target:Settings.theme', owner='a')\n"
        "def theme(self):\n    return 'patched-' + self._theme\n\n"
        "@patch('target:Settings.who', owner='a')\n"
        "@classmethod\n"
        "def who(cls):\n    return 'patched'\n\n"
        "@patch('target:Settings.static', owner='a')\n"
        "@staticmethod\n"
        "def static():\n    return 'patched-static'\n",
    )
    target, plugin = load("target"), load("plugin")
    registry = applied(manifest_of(plugin))
    assert registry.apply()
    settings = target.Settings()
    assert settings.theme == "patched-default"
    assert target.Settings.who() == "patched"
    assert isinstance(target.Settings.__dict__["who"], classmethod)
    assert target.Settings.static() == "patched-static"
    assert isinstance(target.Settings.__dict__["static"], staticmethod)
    # setter 未被替换，仍可写
    settings.theme = "dark"
    assert settings.theme == "patched-dark"
    registry.revert_all()
    assert settings.theme == "dark"
    assert target.Settings.who() == "core"
    assert target.Settings.static() == "core-static"


def test_property_setter_only(workspace):
    write(
        workspace,
        "target",
        "class Box:\n"
        "    def __init__(self):\n        self._v = 0\n\n"
        "    @property\n    def v(self):\n        return self._v\n\n"
        "    @v.setter\n    def v(self, value):\n        self._v = value\n",
    )
    write(
        workspace,
        "plugin",
        "from funcpatch import patch\n\n"
        "@patch('target:Box.v', owner='a', kind='property_set')\n"
        "def v(self, value):\n    self._v = value * 10\n",
    )
    target, plugin = load("target"), load("plugin")
    registry = applied(manifest_of(plugin))
    assert registry.apply()
    box = target.Box()
    box.v = 4
    assert box.v == 40
    assert claims_snapshot() == {"target:Box.v#property_set": "a"}
    registry.revert_all()
    box.v = 4
    assert box.v == 4


def test_recursion_and_mutual_calls_bind_to_replacements(workspace):
    """同一清单里的替换实现互相调用时，解析到替换后的实现。"""
    write(
        workspace,
        "target",
        "def b(x):\n    return x + 1\n\n"
        "def a(x):\n    if x <= 0:\n        return 0\n    return b(x) + a(x - 1)\n",
    )
    write(
        workspace,
        "plugin",
        "from funcpatch import patch\n\n"
        "@patch('target:a', owner='a')\n"
        "def a(x):\n    if x <= 0:\n        return 0\n    return b(x) + a(x - 1)\n\n"
        "@patch('target:b', owner='a')\n"
        "def b(x):\n    return x + 100\n",
    )
    target, plugin = load("target"), load("plugin")
    registry = applied(manifest_of(plugin))
    assert registry.apply()
    # a 递归调自己 → 替换版；b → 替换版：a(1)=101+0, a(2)=102+101
    assert target.a(2) == 203
    registry.revert_all()
    assert target.a(2) == 5


def test_local_helper_is_bundled(workspace):
    """插件模块里的助手函数随单元部署，部署后不依赖插件模块。"""
    write(workspace, "target", "def compute(x):\n    return x + 1\n")
    write(
        workspace,
        "plugin",
        "from funcpatch import patch\n\n"
        "def helper(x):\n    return x * 10\n\n"
        "@patch('target:compute', owner='a')\n"
        "def compute(x):\n    return helper(x) + 1\n",
    )
    target, plugin = load("target"), load("plugin")
    registry = applied(manifest_of(plugin))
    assert registry.apply()
    assert target.compute(2) == 21
    assert not hasattr(target, "helper")


def test_imported_symbol_resolves_from_target(workspace):
    """导入的名字在部署时绑定到目标环境的符号。"""
    write(workspace, "target", "import math\n\ndef compute(x):\n    return x + 1\n")
    write(
        workspace,
        "plugin",
        "import math\n\n"
        "from funcpatch import patch\n\n"
        "@patch('target:compute', owner='a')\n"
        "def compute(x):\n    return math.floor(x) + 100\n",
    )
    target, plugin = load("target"), load("plugin")
    registry = applied(manifest_of(plugin))
    assert registry.apply()
    assert target.compute(1.7) == 101


def test_verified_dependency_drift_rejects_whole_manifest(workspace):
    """按引用校验的符号漂移时，整份清单拒绝，不留半成品。"""
    write(
        workspace,
        "target",
        "def helper(x):\n    return x + 1\n\ndef compute(x):\n    return helper(x)\n",
    )
    write(
        workspace,
        "plugin",
        "from funcpatch import patch\n\n"
        "@patch('target:compute', owner='a')\n"
        "def compute(x):\n    return helper(x) * 2\n",
    )
    target, plugin = load("target"), load("plugin")
    manifest = manifest_of(plugin)
    refs = manifest.units[0].references
    assert [(r.target, r.mode, r.name) for r in refs] == [("target:helper", "verify", "helper")]
    assert refs[0].base_fingerprint

    registry = applied(manifest)
    assert registry.apply()
    assert target.compute(1) == 4
    registry.revert_all()

    # 目标环境里 helper 变了
    write(
        workspace,
        "target",
        "def helper(x):\n    return x + 2\n\ndef compute(x):\n    return helper(x)\n",
    )
    target = load("target")
    with pytest.raises(PatchRejectedError, match="依赖漂移"):
        applied(manifest).apply()
    assert target.compute(1) == 3


def test_single_owner_per_target(workspace):
    write(workspace, "target", "def compute(x):\n    return x + 1\n")
    for owner, value in (("a", 2), ("b", 3)):
        write(
            workspace,
            f"plugin_{owner}",
            "from funcpatch import patch\n\n"
            f"@patch('target:compute', owner='{owner}')\n"
            f"def compute(x):\n    return x * {value}\n",
        )
    target = load("target")
    first, second = load("plugin_a"), load("plugin_b")
    # 两份清单都基于未打补丁的目标生成
    manifest_a, manifest_b = manifest_of(first), manifest_of(second)
    registry = applied(manifest_a)
    assert registry.apply()
    with pytest.raises(ConflictError, match="已被其它清单占用"):
        applied(manifest_b).apply()
    assert target.compute(1) == 2
    assert claims_snapshot() == {"target:compute": "a"}
    registry.revert_all()
    assert applied(manifest_b).apply()
    assert target.compute(1) == 3


def test_owner_selection(workspace):
    write(workspace, "target", "def compute(x):\n    return x + 1\n")
    write(
        workspace,
        "plugin",
        "from funcpatch import patch\n\n"
        "@patch('target:compute', owner='a')\n"
        "def compute(x):\n    return x * 2\n",
    )
    target, plugin = load("target"), load("plugin")
    manifest = manifest_of(plugin)
    # 选中其它 owner：拒绝
    assert Registry(manifest, selected_owner="b").apply() is False
    assert target.compute(1) == 2
    # 命中
    selected = Registry(manifest, selected_owner="a")
    assert selected.apply() is True
    assert target.compute(1) == 2
    assert selected.revert_all() == 1
    # 直接构造 Registry 不带 selected_owner：调用方已明确要应用这份清单
    registry = Registry(manifest)
    assert registry.apply() is True
    assert registry.revert_all() == 1
    # 清单自身没有 owner：谁也说不清归属，拒绝
    from funcpatch import PatchManifest

    assert Registry(PatchManifest(units=manifest.units)).apply() is False
    assert target.compute(1) == 2


def test_manifest_without_owner_rejected(workspace):
    from funcpatch import PatchManifest

    assert Registry(PatchManifest()).apply() is False
    assert validate_manifest(PatchManifest()).ok is False


def test_failure_is_atomic(workspace):
    """第二个单元合成失败时，第一个单元也不生效，占用全部释放。"""
    from dataclasses import replace

    write(
        workspace,
        "target",
        "def good(x):\n    return x\n\ndef bad(x):\n    return x\n",
    )
    write(
        workspace,
        "plugin",
        "from funcpatch import patch\n\n"
        "@patch('target:good', owner='a')\n"
        "def good(x):\n    return x + 1\n\n"
        "@patch('target:bad', owner='a')\n"
        "def bad(x):\n    return x + 1\n",
    )
    target, plugin = load("target"), load("plugin")
    manifest = manifest_of(plugin)
    # 第二个单元的替代实现引用了目标模块里不存在的名字，合成时失败
    broken = replace(manifest.units[1], payload="def bad(x=undefined_name):\n    return x\n")
    registry = Registry(replace(manifest, units=(manifest.units[0], broken)), strict=False)
    assert registry.apply() is False
    assert target.good(1) == 1
    assert target.bad(1) == 1
    assert claims_snapshot() == {}


def test_from_import_aliases_follow(workspace):
    write(workspace, "target", "def compute(x):\n    return x + 1\n")
    write(workspace, "consumer", "from target import compute\n")
    write(
        workspace,
        "plugin",
        "from funcpatch import patch\n\n"
        "@patch('target:compute', owner='a')\n"
        "def compute(x):\n    return x * 2\n",
    )
    target, consumer, plugin = load("target"), load("consumer"), load("plugin")
    registry = applied(manifest_of(plugin))
    assert registry.apply()
    assert consumer.compute(2) == 4
    registry.revert_all()
    assert consumer.compute(2) == 3
    assert consumer.compute is target.compute


def test_manifest_serialization_roundtrip(workspace):
    write(workspace, "target", "def compute(x):\n    return x + 1\n")
    write(
        workspace,
        "plugin",
        "from funcpatch import patch\n\n"
        "@patch('target:compute', owner='a')\n"
        "def compute(x):\n    return x * 2\n",
    )
    from funcpatch import PatchManifest

    target, plugin = load("target"), load("plugin")
    manifest = manifest_of(plugin)
    restored = PatchManifest.from_dict(manifest.to_dict())
    assert restored == manifest
    target = load("target")
    assert applied(restored).apply()
    assert target.compute(4) == 8


def test_declaration_rules(workspace):
    write(workspace, "target", "def compute(x):\n    return x\n")
    write(
        workspace,
        "plugin_mixed",
        "from funcpatch import patch\n\n"
        "@patch('target:compute', owner='a')\n"
        "def one(x):\n    return x\n\n"
        "@patch('target:compute', owner='b')\n"
        "def two(x):\n    return x\n",
    )
    plugin = load("plugin_mixed")
    with pytest.raises(Exception, match="多个 owner"):
        manifest_from_functions(plugin)
    with pytest.raises(Exception, match="重复声明"):
        manifest_from_functions(plugin, owner="a")
    with pytest.raises(ValueError, match="owner"):
        patch("target:compute", owner="")
    with pytest.raises(ValueError, match="module:attr"):
        patch("target", owner="a")


def test_name_differs_from_target(workspace):
    write(workspace, "target", "def compute(x):\n    return x + 1\n")
    write(
        workspace,
        "plugin",
        "from funcpatch import patch\n\n"
        "@patch('target:compute', owner='a')\n"
        "def my_compute(x):\n    if x <= 0:\n        return 0\n    return my_compute(x - 1) + 1\n",
    )
    target, plugin = load("target"), load("plugin")
    registry = applied(manifest_of(plugin))
    assert registry.apply()
    assert target.compute(3) == 3


def test_relative_import_resolves_to_package(workspace):
    """插件与目标同包时，相对导入折算成绝对模块名，按引用校验。"""
    package = workspace / "apppkg"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "core.py").write_text(
        "def helper(x):\n    return x + 1\n\ndef compute(x):\n    return helper(x)\n",
        encoding="utf-8",
    )
    (package / "patches.py").write_text(
        "from funcpatch import patch\n\n"
        "from .core import helper\n\n"
        "@patch('apppkg.core:compute', owner='a')\n"
        "def compute(x):\n    return helper(x) * 2\n",
        encoding="utf-8",
    )
    core, plugin = load("apppkg.core"), load("apppkg.patches")
    (ref,) = manifest_of(plugin).units[0].references
    assert (ref.target, ref.mode, ref.name) == ("apppkg.core:helper", "verify", "helper")
    assert ref.base_fingerprint

    registry = applied(manifest_of(plugin))
    assert registry.apply()
    assert core.compute(1) == 4


def test_owner_filter_does_not_reference_other_owner_units(workspace):
    """按 owner 过滤后，对其它 owner 声明的引用不能留在本清单里。"""
    write(workspace, "target", "def helper(x):\n    return x\n\ndef fa(x):\n    return helper(x)\n")
    write(
        workspace,
        "plugin_multi",
        "from funcpatch import patch\n\n"
        "@patch('target:helper', owner='b')\n"
        "def helper(x):\n    return x + 1\n\n"
        "@patch('target:fa', owner='a')\n"
        "def fa(x):\n    return helper(x) * 2\n",
    )
    target, plugin = load("target"), load("plugin_multi")
    manifest = manifest_of(plugin, owner="a")
    assert [u.target for u in manifest.units] == ["target:fa"]
    assert Registry(manifest, selected_owner="a").check() == []

    registry = applied(manifest)
    assert registry.apply()
    # helper 取自目标环境（+1），fa 替换后 *2
    assert target.fa(1) == 4


def test_verify_reference_without_source_is_rejected(workspace):
    """带基线指纹的引用取不到源码时拒绝，不静默放过。"""
    from dataclasses import replace

    from funcpatch import Reference

    write(workspace, "target", "def compute(x):\n    return x + 1\n")
    write(
        workspace,
        "plugin",
        "from funcpatch import patch\n\n"
        "@patch('target:compute', owner='a')\n"
        "def compute(x):\n    return x * 2\n",
    )
    target, plugin = load("target"), load("plugin")
    manifest = manifest_of(plugin)
    unit = replace(
        manifest.units[0],
        references=(
            Reference(
                target="builtins:len",
                kind="function",
                mode="verify",
                name="len",
                base_fingerprint="0000000000000000",
            ),
        ),
    )
    registry = applied(replace(manifest, units=(unit,)))
    with pytest.raises(PatchRejectedError, match="源码不可读取"):
        registry.apply()
    assert target.compute(1) == 2


def test_descriptor_kind_inferred_from_target(workspace):
    """替代实现不写描述符装饰器时，种类以目标实际的对象为准。"""
    write(
        workspace,
        "target",
        "class Settings:\n"
        "    def __init__(self):\n        self._theme = 'default'\n\n"
        "    @property\n    def theme(self):\n        return self._theme\n\n"
        "    @theme.setter\n    def theme(self, value):\n        self._theme = value\n\n"
        "    @classmethod\n    def who(cls):\n        return 'core'\n\n"
        "    @staticmethod\n    def static():\n        return 'core-static'\n",
    )
    write(
        workspace,
        "plugin",
        "from funcpatch import patch\n\n"
        "@patch('target:Settings.theme', owner='a')\n"
        "def theme(self):\n    return 'patched-' + self._theme\n\n"
        "@patch('target:Settings.theme', owner='a', kind='property_set')\n"
        "def theme_setter(self, value):\n    self._theme = value * 2\n\n"
        "@patch('target:Settings.who', owner='a')\n"
        "def who(cls):\n    return 'patched'\n\n"
        "@patch('target:Settings.static', owner='a')\n"
        "def static():\n    return 'patched-static'\n",
    )
    target, plugin = load("target"), load("plugin")
    manifest = manifest_of(plugin)
    assert {u.kind for u in manifest.units} == {
        "property_get",
        "property_set",
        "classmethod",
        "staticmethod",
    }

    registry = applied(manifest)
    assert registry.apply()
    settings = target.Settings()
    assert settings.theme == "patched-default"
    assert isinstance(target.Settings.__dict__["who"], classmethod)
    assert isinstance(target.Settings.__dict__["static"], staticmethod)
    settings.theme = "dark"
    assert settings.theme == "patched-darkdark"
    assert target.Settings.who() == "patched"
    assert target.Settings.static() == "patched-static"

    registry.revert_all()
    assert isinstance(target.Settings.__dict__["who"], classmethod)
    assert isinstance(target.Settings.__dict__["static"], staticmethod)
    assert target.Settings.who() == "core"
    assert target.Settings.static() == "core-static"
    settings.theme = "plain"
    assert settings.theme == "plain"
