"""引用归属：模块别名、子模块导入、随单元部署、盲区、类成员。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from conftest import applied, load

from funcpatch import PatchRejectedError, generate_manifest

HELPERS = "def scale(x):\n    return x * 10\n"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, encoding="utf-8", check=True
    )


def _repo(tmp_path: Path, base: str, head: str) -> Path:
    """最小仓库：src/app/core.py 从 base 改到 head，src/app/helpers.py 不变。"""
    repo = tmp_path / "repo"
    (repo / "src" / "app").mkdir(parents=True)
    (repo / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "app" / "helpers.py").write_text(HELPERS, encoding="utf-8")
    (repo / "src" / "app" / "core.py").write_text(base, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    (repo / "src" / "app" / "core.py").write_text(head, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "head")
    return repo


def _deploy(workspace: Path, core: str) -> None:
    (workspace / "app").mkdir(exist_ok=True)
    (workspace / "app" / "__init__.py").write_text("", encoding="utf-8")
    (workspace / "app" / "helpers.py").write_text(HELPERS, encoding="utf-8")
    (workspace / "app" / "core.py").write_text(core, encoding="utf-8")


def _refs(manifest) -> dict[str, tuple[str, str, str, bool]]:
    unit = manifest.units[0]
    return {r.name: (r.target, r.kind, r.mode, bool(r.base_fingerprint)) for r in unit.references}


def test_module_alias_attribute_is_verified(tmp_path: Path, workspace: Path):
    base = "def compute(x):\n    return x\n"
    head = "import app.helpers as helpers\n\ndef compute(x):\n    return helpers.scale(x)\n"
    manifest = generate_manifest(_repo(tmp_path, base, head), "HEAD~1", "HEAD", owner="cust")
    assert _refs(manifest) == {
        "helpers": ("app.helpers", "module", "verify", False),
        "": ("app.helpers:scale", "function", "verify", True),
    }

    _deploy(workspace, base)
    core = load("app.core")
    registry = applied(manifest)
    assert registry.apply()
    assert core.compute(2) == 20
    registry.revert_all()

    # 被引用的符号在目标环境里漂移：拒绝
    (workspace / "app" / "helpers.py").write_text("def scale(x):\n    return x\n", encoding="utf-8")
    with pytest.raises(PatchRejectedError, match="依赖漂移 app.helpers:scale"):
        applied(manifest).apply()


def test_submodule_import_is_a_module_reference(tmp_path: Path):
    base = "def compute(x):\n    return x\n"
    head = "from app import helpers\n\ndef compute(x):\n    return helpers.scale(x)\n"
    manifest = generate_manifest(_repo(tmp_path, base, head), "HEAD~1", "HEAD", owner="cust")
    assert _refs(manifest) == {
        "helpers": ("app.helpers", "module", "verify", False),
        "": ("app.helpers:scale", "function", "verify", True),
    }


def test_third_party_module_is_left_to_the_environment(tmp_path: Path):
    base = "def compute(x):\n    return x\n"
    head = "import os\n\ndef compute(x):\n    return os.getcwd() + str(x)\n"
    manifest = generate_manifest(_repo(tmp_path, base, head), "HEAD~1", "HEAD", owner="cust")
    # os 不在基线里：只绑定模块，不校验 getcwd
    assert _refs(manifest) == {"os": ("os", "module", "verify", False)}


def test_new_helper_is_bundled_with_the_unit(tmp_path: Path, workspace: Path):
    base = "def compute(x):\n    return x\n"
    head = "def extra(x):\n    return x + 1\n\ndef compute(x):\n    return extra(x) * 2\n"
    manifest = generate_manifest(_repo(tmp_path, base, head), "HEAD~1", "HEAD", owner="cust")
    unit = manifest.units[0]
    assert [u.target for u in manifest.units] == ["app.core:compute"]
    assert unit.references == ()
    assert (
        unit.payload
        == "def extra(x):\n    return x + 1\ndef compute(x):\n    return extra(x) * 2\n"
    )

    _deploy(workspace, base)
    core = load("app.core")
    assert applied(manifest).apply()
    assert core.compute(1) == 4
    assert not hasattr(core, "extra")


def test_unresolved_and_dynamic_references_are_recorded(tmp_path: Path):
    base = "def compute(x):\n    return x\n"
    head = "def compute(x):\n    return mystery(x) + getattr(x, 'y')\n"
    manifest = generate_manifest(_repo(tmp_path, base, head), "HEAD~1", "HEAD", owner="cust")
    found = {(u.kind, u.site) for u in manifest.uncertainties}
    assert ("unresolved", "app.core:compute: mystery") in found
    assert ("getattr", "app.core:compute") in found
    assert manifest.units[0].references == ()


def test_unchanged_class_and_member_are_verified(tmp_path: Path, workspace: Path):
    base = (
        "class Service:\n"
        "    @staticmethod\n"
        "    def build():\n        return 1\n\n"
        "def compute():\n    return Service.build()\n"
    )
    head = base.replace("return Service.build()", "return Service.build() + 1")
    manifest = generate_manifest(_repo(tmp_path, base, head), "HEAD~1", "HEAD", owner="cust")
    assert _refs(manifest) == {
        "Service": ("app.core:Service", "class", "verify", True),
        "": ("app.core:Service.build", "staticmethod", "verify", True),
    }

    _deploy(workspace, base)
    core = load("app.core")
    assert applied(manifest).apply()
    assert core.compute() == 2


def test_changed_class_is_bundled(tmp_path: Path, workspace: Path):
    base = (
        "class Service:\n"
        "    def build(self):\n        return 1\n\n"
        "def compute():\n    return Service().build()\n"
    )
    head = (
        "class Service:\n"
        "    def build(self):\n        return 2\n\n"
        "def compute():\n    return Service().build() + 1\n"
    )
    manifest = generate_manifest(_repo(tmp_path, base, head), "HEAD~1", "HEAD", owner="cust")
    unit = manifest.unit_for("app.core:compute")
    assert unit is not None
    assert unit.references == ()
    assert unit.payload.startswith("class Service:")

    _deploy(workspace, base)
    core = load("app.core")
    assert applied(manifest).apply()
    assert core.compute() == 3


def test_renamed_file_is_compared_against_its_old_path(tmp_path: Path):
    base = "def compute(x):\n    return x\n"
    head = "def compute(x):\n    return x * 5\n"
    repo = _repo(tmp_path, base, head)
    (repo / "src" / "app" / "core.py").rename(repo / "src" / "app" / "engine.py")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "rename")
    manifest = generate_manifest(repo, "HEAD~2", "HEAD", owner="cust")
    assert [u.target for u in manifest.units] == ["app.engine:compute"]
