"""引导层、部署配置与 CLI。"""

from __future__ import annotations

import json
import sys

import pytest
from conftest import load, write

from funcpatch import (
    PatchManifest,
    Registry,
    Selection,
    bootstrap,
    get_registry,
    load_selection,
    manifest_from_functions,
    parse_enabled,
    shutdown,
    validate_manifest,
)
from funcpatch.cli import main

PLUGIN = (
    "from funcpatch import patch\n\n"
    "@patch('target:compute', owner='{owner}')\n"
    "def compute(x):\n    return x * {value}\n"
)


def _plugin(workspace, owner: str, value: int) -> object:
    write(workspace, f"plugin_{owner}", PLUGIN.format(owner=owner, value=value))
    return load(f"plugin_{owner}")


def test_selection_sources(tmp_path, monkeypatch):
    monkeypatch.delenv("FUNC_PATCH_OWNER", raising=False)
    monkeypatch.delenv("FUNC_PATCH_ENABLED", raising=False)
    monkeypatch.delenv("FUNC_PATCH_CONFIG", raising=False)
    config = tmp_path / "funcpatch.toml"
    config.write_text('[funcpatch]\nowner = "from_toml"\n', encoding="utf-8")

    assert load_selection(config).owner == "from_toml"
    assert load_selection(tmp_path / "missing.toml").owner == ""

    # 环境变量覆盖 toml
    monkeypatch.setenv("FUNC_PATCH_OWNER", "from_env")
    assert load_selection(config).owner == "from_env"
    monkeypatch.setenv("FUNC_PATCH_ENABLED", "off")
    assert load_selection(config) == Selection(owner="from_env", enabled=False)
    # 显式传入的路径优先于 FUNC_PATCH_CONFIG
    monkeypatch.setenv("FUNC_PATCH_CONFIG", str(tmp_path / "missing.toml"))
    assert load_selection(config).owner == "from_env"


def test_parse_enabled():
    assert parse_enabled("true") is True
    assert parse_enabled("1") is True
    assert parse_enabled("") is False
    assert parse_enabled("OFF") is False
    assert parse_enabled("no") is False


def test_selection_selects():
    chosen = Selection(owner="a", enabled=True)
    assert chosen.selects("a") is True
    assert chosen.selects("b") is False
    assert chosen.selects("") is False
    assert Selection(owner="a", enabled=False).selects("a") is False
    assert Selection().selects("a") is False


def test_bootstrap_applies_on_import(workspace):
    target_source = "def compute(x):\n    return x + 1\n"
    write(workspace, "target", target_source)
    target = load("target")
    plugin = _plugin(workspace, "a", 2)
    manifest = manifest_from_functions(plugin)

    # 目标模块已导入：bootstrap 时立即应用
    registry = bootstrap([manifest], Selection(owner="a"))
    assert registry is bootstrap([manifest], Selection(owner="a"))  # 幂等
    assert get_registry() is registry
    assert registry.applied_targets == ("target:compute",)
    assert target.compute(3) == 6
    assert shutdown() == 1
    assert get_registry() is None
    assert target.compute(3) == 4


def test_bootstrap_applies_when_module_imports_later(workspace):
    """目标模块不在 sys.modules 里：导入后钩子在首次导入时应用。"""
    write(workspace, "target", "def compute(x):\n    return x + 1\n")
    plugin = _plugin(workspace, "a", 2)
    manifest = manifest_from_functions(plugin)
    sys.modules.pop("target", None)
    bootstrap([manifest], Selection(owner="a"))
    target = load("target")
    assert target.compute(3) == 6
    shutdown()
    assert target.compute(3) == 4


def test_bootstrap_selects_one_owner(workspace):
    write(workspace, "target", "def compute(x):\n    return x + 1\n")
    target = load("target")
    manifests = [
        manifest_from_functions(_plugin(workspace, owner, value))
        for owner, value in (("a", 2), ("b", 3))
    ]

    bootstrap(manifests, Selection(owner="b"))
    assert target.compute(3) == 9
    shutdown()

    # 没配 owner：谁都不应用
    bootstrap(manifests, Selection())
    assert target.compute(3) == 4
    assert shutdown() == 0

    # 全局关闭
    bootstrap(manifests, Selection(owner="a", enabled=False))
    assert target.compute(3) == 4
    shutdown()


def test_bootstrap_merges_same_owner(workspace):
    write(workspace, "target", "def one(x):\n    return x\n\ndef two(x):\n    return x\n")
    target = load("target")
    write(
        workspace,
        "plugin_one",
        "from funcpatch import patch\n\n"
        "@patch('target:one', owner='a')\n"
        "def one(x):\n    return x + 1\n",
    )
    write(
        workspace,
        "plugin_two",
        "from funcpatch import patch\n\n"
        "@patch('target:two', owner='a')\n"
        "def two(x):\n    return x + 2\n",
    )
    manifests = [
        manifest_from_functions(load("plugin_one")),
        manifest_from_functions(load("plugin_two")),
    ]
    bootstrap(manifests, Selection(owner="a"))
    assert (target.one(1), target.two(1)) == (2, 3)
    shutdown()


def test_bootstrap_rejects_overlapping_manifests(workspace):
    from funcpatch import ValidationError

    write(workspace, "target", "def compute(x):\n    return x + 1\n")
    load("target")
    first = manifest_from_functions(_plugin(workspace, "a", 2))
    second = manifest_from_functions(_plugin(workspace, "b", 3))
    # 伪造两份同 owner、同一目标的清单
    clash = PatchManifest(owner="a", units=second.units)
    with pytest.raises(ValidationError, match="重复"):
        bootstrap([first, clash], Selection(owner="a"))


def test_merge_allows_property_parts_from_different_manifests():
    """getter 与 setter 分属两份同 owner 的清单时能合并。"""
    from funcpatch import PatchUnit

    def unit(kind: str) -> PatchUnit:
        return PatchUnit(
            target="m:C.p", kind=kind, payload="def p(self):\n    pass\n", base_fingerprint="x"
        )

    getter = PatchManifest(owner="o", units=(unit("property_get"),))
    setter = PatchManifest(owner="o", units=(unit("property_set"),))
    merged = getter.merged_with(setter)
    assert [u.kind for u in merged.units] == ["property_get", "property_set"]

    with pytest.raises(Exception, match="重复"):
        getter.merged_with(PatchManifest(owner="o", units=(unit("property_get"),)))


def test_deferred_cross_module_replace_binds_to_replacement(workspace):
    """分批应用时，先装单元的命名空间要改绑到后装单元的替换实现。"""
    package = workspace / "pkg"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "a.py").write_text("def fa(x):\n    return x + 1\n", encoding="utf-8")
    (package / "b.py").write_text(
        "from pkg.a import fa\n\ndef gb(x):\n    return fa(x)\n", encoding="utf-8"
    )
    write(
        workspace,
        "plugin",
        "from funcpatch import patch\n\n"
        "@patch('pkg.a:fa', owner='o')\n"
        "def fa(x):\n    return x * 10\n\n"
        "@patch('pkg.b:gb', owner='o')\n"
        "def gb(x):\n    return fa(x) + 1\n",
    )
    a, b, plugin = load("pkg.a"), load("pkg.b"), load("plugin")

    registry = Registry(manifest_from_functions(plugin), selected_owner="o", strict=True)
    assert registry.apply({"pkg.b"})
    assert registry.apply({"pkg.a"})
    # fa(2)=20，gb 调用的也是替换后的 fa：21
    assert a.fa(2) == 20
    assert b.gb(2) == 21


def test_failed_batch_rolls_back_and_blocks_later_batches(workspace):
    """一批失败后回滚已装部分，并拒绝后续批次，不留半个清单。"""
    package = workspace / "pkg"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "a.py").write_text("def fa(x):\n    return x + 1\n", encoding="utf-8")
    (package / "b.py").write_text("def gb(x):\n    return x + 1\n", encoding="utf-8")
    write(
        workspace,
        "plugin",
        "from funcpatch import patch\n\n"
        "@patch('pkg.a:fa', owner='o')\n"
        "def fa(x):\n    return x * 10\n\n"
        "@patch('pkg.b:gb', owner='o')\n"
        "def gb(x):\n    return x * 10\n",
    )
    a, b, plugin = load("pkg.a"), load("pkg.b"), load("plugin")
    manifest = manifest_from_functions(plugin)

    # b 在部署环境里已漂移
    (package / "b.py").write_text("def gb(x):\n    return x + 2\n", encoding="utf-8")
    b = load("pkg.b")

    registry = Registry(manifest, selected_owner="o")
    assert registry.apply({"pkg.a"})
    assert registry.apply({"pkg.b"}) is False
    reverted = registry.revert_all()
    assert reverted == 1
    assert a.fa(1) == 2 and b.gb(1) == 3
    # 失败已锁定：即使漂移修好也不再应用
    (package / "b.py").write_text("def gb(x):\n    return x + 1\n", encoding="utf-8")
    b = load("pkg.b")
    assert registry.apply({"pkg.b"}) is False
    assert b.gb(1) == 2


def test_missing_toml_parser_is_reported(tmp_path, monkeypatch, caplog):
    """配置了 funcpatch.toml 但没有 TOML 解析器时，必须报错而不是静默忽略。"""
    import funcpatch.config as config

    config_path = tmp_path / "funcpatch.toml"
    config_path.write_text('[funcpatch]\nowner = "x"\n', encoding="utf-8")
    monkeypatch.setattr(config, "_toml", None)
    monkeypatch.delenv("FUNC_PATCH_OWNER", raising=False)

    with caplog.at_level("ERROR", logger="funcpatch.config"):
        selection = config.load_selection(config_path)
    assert selection.owner == ""
    assert "TOML" in caplog.text


def test_discover_manifests(tmp_path, monkeypatch, workspace):
    """entry point 与 funcpatch.manifests 包里的清单都能被发现。"""
    import funcpatch.loader as loader

    write(workspace, "target", "def compute(x):\n    return x + 1\n")
    load("target")
    manifest = manifest_from_functions(_plugin(workspace, "a", 2))

    package = workspace / "fp_manifests"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    payload = json.dumps(manifest.to_dict())
    (package / "client_a.py").write_text(
        "import json\n\n"
        "from funcpatch import PatchManifest\n\n"
        f"manifest = PatchManifest.from_dict(json.loads({payload!r}))\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(loader, "PACKAGE", "fp_manifests")

    found = loader.discover_manifests()
    assert [m.owner for m in found] == ["a"]
    assert found[0] == manifest

    # 包里某个模块导入失败不影响其它清单
    (package / "broken.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
    assert loader.discover_manifests() == found
    assert loader.get_registry() is None


def test_entry_point_manifest(monkeypatch):
    import funcpatch.loader as loader

    manifest = PatchManifest(owner="ep")

    class _Entry:
        name = "ep"

        def load(self):
            return lambda: manifest

    monkeypatch.setattr(loader.importlib.metadata, "entry_points", lambda group: [_Entry()])
    monkeypatch.setattr(loader, "PACKAGE", "funcpatch.manifests_absent")
    assert loader.discover_manifests() == [manifest]


def test_cli_manifest_check_claims(workspace, tmp_path, capsys):
    write(workspace, "target", "def compute(x):\n    return x + 1\n")
    plugin = _plugin(workspace, "a", 2)
    manifest_file = tmp_path / "manifest.json"
    manifest_file.write_text(
        json.dumps(manifest_from_functions(plugin).to_dict(), ensure_ascii=False),
        encoding="utf-8",
    )
    target = load("target")

    assert main(["check", "--manifest", str(manifest_file), "--owner", "a"]) == 0
    assert "清单可应用" in capsys.readouterr().out
    assert target.compute(1) == 2  # check 是只读的

    assert main(["check", "--manifest", str(manifest_file), "--owner", "b"]) == 1
    assert "owner 未命中" in capsys.readouterr().out

    assert main(["claims"]) == 0
    assert json.loads(capsys.readouterr().out) == {}

    out = tmp_path / "m.json"
    result = main(
        [
            "manifest",
            "--repo",
            str(tmp_path),
            "--base",
            "a",
            "--head",
            "b",
            "--owner",
            "a",
            "--out",
            str(out),
        ]
    )
    assert result == 2
    assert "funcpatch:" in capsys.readouterr().out


def test_cli_manifest_writes_file(workspace, tmp_path, capsys):
    """manifest 子命令把清单写到文件并打印摘要。"""
    import subprocess

    repo = tmp_path / "repo"
    (repo / "src" / "app").mkdir(parents=True)
    (repo / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "app" / "core.py").write_text(
        "def compute(x):\n    return x\n", encoding="utf-8"
    )
    for args in (
        ["init", "-q"],
        ["config", "user.email", "t@t"],
        ["config", "user.name", "t"],
        ["add", "-A"],
        ["commit", "-qm", "base"],
    ):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    (repo / "src" / "app" / "core.py").write_text(
        "def compute(x):\n    return x * 2\n", encoding="utf-8"
    )
    subprocess.run(["git", "commit", "-aqm", "head"], cwd=repo, check=True, capture_output=True)

    out = tmp_path / "out" / "manifest.json"
    assert (
        main(
            [
                "-v",
                "manifest",
                "--repo",
                str(repo),
                "--base",
                "HEAD~1",
                "--head",
                "HEAD",
                "--owner",
                "a",
                "--out",
                str(out),
            ]
        )
        == 0
    )
    printed = capsys.readouterr().out
    assert "单元 1 个" in printed
    assert "app.core:compute" in printed
    restored = PatchManifest.from_dict(json.loads(out.read_text(encoding="utf-8")))
    assert restored.owner == "a"
    assert [u.target for u in restored.units] == ["app.core:compute"]


def test_validate_manifest(workspace):
    write(workspace, "target", "def compute(x):\n    return x + 1\n")
    plugin = _plugin(workspace, "a", 2)
    manifest = manifest_from_functions(plugin)
    assert validate_manifest(manifest).ok is True
    assert validate_manifest(manifest, owner="a").ok is True
    result = validate_manifest(manifest, owner="b")
    assert result.ok is False
    assert result.to_dict()["problems"] == result.problems

    with pytest.raises(Exception, match="结构不合法"):
        PatchManifest.from_dict({"units": [{"target": "m:f"}]})
