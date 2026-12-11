"""从 git commit 范围生成清单，并在基线环境里端到端应用。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from conftest import applied, load, write

from funcpatch import GenerationError, PatchRejectedError, generate_manifest, module_name

BASE = (
    "BASE = 1\n\n"
    "def c(x):\n    return x + BASE\n\n"
    "def b(x):\n    return c(x) + 2\n\n"
    "def a(x):\n    return b(x) + 1\n\n"
    "class Service:\n"
    "    def process(self, x):\n        return compute(x)\n\n"
    "    @property\n"
    "    def value(self):\n        return 5\n\n"
    "    @value.setter\n"
    "    def value(self, v):\n        self._v = v\n\n"
    "def compute(x):\n    return x * 2\n"
)
HEAD = (
    "BASE = 1\n\n"
    "def c(x):\n    return x + BASE + 100\n\n"
    "def b(x):\n    return c(x) + 2\n\n"
    "def a(x):\n    return b(x) + 10\n\n"
    "class Service:\n"
    "    def process(self, x):\n        return compute(x) + 1\n\n"
    "    @property\n"
    "    def value(self):\n        return 105\n\n"
    "    @value.setter\n"
    "    def value(self, v):\n        self._v = v + 1\n\n"
    "def compute(x):\n    return x * 3\n"
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """最小真实仓库：base 提交后改动 a、c、Service.process、property、compute。"""
    r = tmp_path / "repo"
    (r / "src" / "app").mkdir(parents=True)
    (r / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
    (r / "src" / "app" / "core.py").write_text(BASE, encoding="utf-8")
    (r / "src" / "app" / "helpers.py").write_text(
        "def scale(x):\n    return x * 10\n", encoding="utf-8"
    )
    _git(r, "init", "-q")
    _git(r, "config", "user.email", "t@t")
    _git(r, "config", "user.name", "t")
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "base")
    (r / "src" / "app" / "core.py").write_text(HEAD, encoding="utf-8")
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "change")
    return r


@pytest.fixture
def deployed(repo: Path, workspace: Path) -> Path:
    """基线版本的部署环境。"""
    (workspace / "app").mkdir()
    (workspace / "app" / "__init__.py").write_text("", encoding="utf-8")
    (workspace / "app" / "core.py").write_text(BASE, encoding="utf-8")
    (workspace / "app" / "helpers.py").write_text(
        "def scale(x):\n    return x * 10\n", encoding="utf-8"
    )
    return workspace


def test_module_name():
    assert module_name("src/app/core.py") == "app.core"
    assert module_name("app/__init__.py") == "app"
    assert module_name("tests/test_x.py") == ""
    assert module_name("src/app/not-a-module.py") == ""


def test_only_changed_symbols_become_units(repo: Path):
    manifest = generate_manifest(repo, "HEAD~1", "HEAD", owner="cust")
    assert manifest.owner == "cust"
    targets = {u.target for u in manifest.units}
    assert targets == {
        "app.core:a",
        "app.core:c",
        "app.core:compute",
        "app.core:Service.process",
        "app.core:Service.value",
    }
    # b 未改；property 的 getter 与 setter 是两个独立单元
    kinds = {u.kind for u in manifest.units if u.target == "app.core:Service.value"}
    assert kinds == {"property_get", "property_set"}
    assert manifest.uncertainties == ()


def test_unchanged_helper_is_verified_not_replaced(repo: Path):
    manifest = generate_manifest(repo, "HEAD~1", "HEAD", owner="cust")
    unit = manifest.unit_for("app.core:a")
    assert unit is not None
    assert [u.target for u in manifest.units].count("app.core:b") == 0
    refs = {r.name: r for r in unit.references}
    # b 未改动：按引用校验。b 调用的 c 是本清单的替换单元，装到模块上后
    # b 在调用时解析到替换实现，不需要 a 直接声明对 c 的引用。
    assert set(refs) == {"b"}
    assert refs["b"].mode == "verify"
    assert refs["b"].target == "app.core:b"
    assert refs["b"].base_fingerprint
    assert manifest.unit_for("app.core:c") is not None


def test_end_to_end_apply_and_revert(repo: Path, deployed: Path):
    manifest = generate_manifest(repo, "HEAD~1", "HEAD", owner="cust")
    core = load("app.core")
    before = core.a(1)
    assert before == 5  # c(1)=2, b(1)=4, a(1)=5

    registry = applied(manifest)
    assert registry.apply() is True
    assert core.a(1) == 114  # a、c 是替换实现，b 是目标环境的原实现
    assert core.compute(2) == 6
    assert core.Service().process(2) == 7
    assert core.Service().value == 105
    assert registry.applied_targets == tuple(u.target for u in manifest.units)

    assert registry.revert_all() == len(manifest.units)
    assert core.a(1) == before
    assert core.compute(2) == 4
    assert core.Service().process(2) == 4
    assert core.Service().value == 5


def test_cross_module_dependency_is_verified(repo: Path, deployed: Path):
    """引用另一个模块的符号：项目内带基线指纹，目标环境漂移则拒绝。"""
    head = HEAD.replace(
        "def compute(x):\n    return x * 3\n",
        "from app.helpers import scale\n\ndef compute(x):\n    return scale(x)\n",
    )
    (repo / "src" / "app" / "core.py").write_text(head, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "use helper")
    manifest = generate_manifest(repo, "HEAD~2", "HEAD", owner="cust")
    unit = manifest.unit_for("app.core:compute")
    assert unit is not None
    ref = next(r for r in unit.references if r.name == "scale")
    assert (ref.target, ref.mode, bool(ref.base_fingerprint)) == (
        "app.helpers:scale",
        "verify",
        True,
    )

    core = load("app.core")
    registry = applied(manifest)
    assert registry.apply()
    assert core.compute(2) == 20
    registry.revert_all()

    # 部署环境里的 helper 漂移：整份清单拒绝
    (deployed / "app" / "helpers.py").write_text("def scale(x):\n    return x\n", encoding="utf-8")
    core = load("app.core")
    with pytest.raises(PatchRejectedError, match="依赖漂移"):
        applied(manifest).apply()
    assert core.compute(2) == 4


def test_baseline_drift_rejected(repo: Path, deployed: Path):
    manifest = generate_manifest(repo, "HEAD~1", "HEAD", owner="cust")
    drifted = BASE.replace("def a(x):\n    return b(x) + 1", "def a(x):\n    return b(x) + 2")
    assert drifted != BASE
    write(deployed, "app/core", drifted)
    core = load("app.core")
    with pytest.raises(PatchRejectedError, match="基线漂移"):
        applied(manifest).apply()
    assert core.a(1) == 6


def test_generation_rejects_bad_input(repo: Path):
    with pytest.raises(GenerationError, match="owner"):
        generate_manifest(repo, "HEAD~1", "HEAD", owner="")
    with pytest.raises(GenerationError, match="相同"):
        generate_manifest(repo, "HEAD", "HEAD", owner="cust")
    with pytest.raises(GenerationError, match="git "):
        generate_manifest(repo, "HEAD~1", "nope", owner="cust")


def test_manifest_serialization(repo: Path):
    from funcpatch import PatchManifest

    manifest = generate_manifest(repo, "HEAD~1", "HEAD", owner="cust")
    assert PatchManifest.from_dict(manifest.to_dict()) == manifest


def _commit_pair(repo: Path, files: dict[str, str], changed: dict[str, str], message: str) -> None:
    """在 repo 里先提交 files，再覆盖成 changed 并提交一次。"""
    for path, source in files.items():
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message)
    for path, source in changed.items():
        (repo / path).write_text(source, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", f"{message}+")


def _new_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "src" / "app").mkdir(parents=True)
    (repo / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    return repo


def test_lambda_does_not_drop_units(tmp_path: Path):
    repo = _new_repo(tmp_path)
    _commit_pair(
        repo,
        {"src/app/core.py": "def compute(xs):\n    return list(xs)\n"},
        {"src/app/core.py": "def compute(xs):\n    return sorted(xs, key=lambda v: -v)\n"},
        "base",
    )
    manifest = generate_manifest(repo, "HEAD~1", "HEAD", owner="cust")
    assert [u.target for u in manifest.units] == ["app.core:compute"]
    assert manifest.uncertainties == ()


def test_value_change_is_recorded_not_turned_into_unit(tmp_path: Path):
    repo = _new_repo(tmp_path)
    _commit_pair(
        repo,
        {"src/app/core.py": "BASE = 1\n\ndef compute(x):\n    return x + BASE\n"},
        {"src/app/core.py": "BASE = 2\n\ndef compute(x):\n    return x + BASE + 1\n"},
        "base",
    )
    manifest = generate_manifest(repo, "HEAD~1", "HEAD", owner="cust")
    assert [u.target for u in manifest.units] == ["app.core:compute"]
    assert [(u.kind, u.site) for u in manifest.uncertainties] == [
        ("value_changed", "app.core:BASE")
    ]
    # 常量随单元部署：替代实现用的是 head 版本的 BASE
    assert manifest.units[0].payload.startswith("BASE = 2")


def test_value_only_change_produces_no_unit(tmp_path: Path):
    repo = _new_repo(tmp_path)
    _commit_pair(
        repo,
        {"src/app/core.py": "BASE = 1\n\ndef compute(x):\n    return x + BASE\n"},
        {"src/app/core.py": "BASE = 2\n\ndef compute(x):\n    return x + BASE\n"},
        "base",
    )
    manifest = generate_manifest(repo, "HEAD~1", "HEAD", owner="cust")
    assert manifest.units == ()
    assert [u.kind for u in manifest.uncertainties] == ["value_changed"]


def test_relative_import_in_package_init_resolves(tmp_path: Path):
    """包 __init__.py 里的相对导入要折算到包自身，而不是上一级。"""
    repo = _new_repo(tmp_path)
    (repo / "src" / "app" / "context.py").write_text("class Context:\n    pass\n", encoding="utf-8")
    _commit_pair(
        repo,
        {"src/app/__init__.py": "from .context import Context\n\n\ndef build():\n    return 1\n"},
        {
            "src/app/__init__.py": "from .context import Context\n\n\ndef build():\n    return Context()\n"
        },
        "base",
    )
    manifest = generate_manifest(repo, "HEAD~1", "HEAD", owner="cust")
    unit = manifest.unit_for("app:build")
    assert unit is not None
    refs = {(r.target, r.name) for r in unit.references}
    assert ("app.context:Context", "Context") in refs
    assert manifest.uncertainties == ()


def test_references_are_deduplicated(tmp_path: Path):
    repo = _new_repo(tmp_path)
    _commit_pair(
        repo,
        {"src/app/core.py": "def compute(x):\n    return x\n"},
        {
            "src/app/core.py": "import os\n\n"
            "def compute(x):\n"
            "    return os.getcwd() + os.sep + str(x)\n"
        },
        "base",
    )
    manifest = generate_manifest(repo, "HEAD~1", "HEAD", owner="cust")
    unit = manifest.units[0]
    assert [r.target for r in unit.references] == ["os"]


def test_unit_depending_on_new_symbol_is_dropped(tmp_path: Path):
    """替换实现依赖目标环境里不存在的同项目符号时，该单元不生成，记为盲区。"""
    repo = _new_repo(tmp_path)
    (repo / "src" / "app" / "helpers.py").write_text(
        "def existing(x):\n    return x\n", encoding="utf-8"
    )
    _commit_pair(
        repo,
        {
            "src/app/helpers.py": "def existing(x):\n    return x\n",
            "src/app/core.py": "from app.helpers import existing\n\n\ndef compute(x):\n    return existing(x)\n",
        },
        {
            "src/app/helpers.py": "def existing(x):\n    return x\n\ndef added(x):\n    return x\n",
            "src/app/core.py": "from app.helpers import added\n\n\ndef compute(x):\n    return added(x)\n",
        },
        "base",
    )
    manifest = generate_manifest(repo, "HEAD~1", "HEAD", owner="cust")
    assert manifest.units == ()
    assert [u.kind for u in manifest.uncertainties] == ["unsupported"]
    assert "app.helpers:added" in manifest.uncertainties[0].site


def test_unit_referencing_reexported_symbol_is_kept(tmp_path: Path):
    """模块通过 import 重导出的符号算作存在，不能误判为缺失。"""
    repo = _new_repo(tmp_path)
    _commit_pair(
        repo,
        {
            "src/app/impl.py": "class Worker:\n    pass\n",
            "src/app/__init__.py": "from app.impl import Worker\n",
            "src/app/core.py": "from app import Worker\n\n\ndef compute():\n    return Worker()\n",
        },
        {
            "src/app/impl.py": "class Worker:\n    pass\n",
            "src/app/__init__.py": "from app.impl import Worker\n",
            "src/app/core.py": "from app import Worker\n\n\ndef compute():\n    return Worker(), 1\n",
        },
        "base",
    )
    manifest = generate_manifest(repo, "HEAD~1", "HEAD", owner="cust")
    assert [u.target for u in manifest.units] == ["app.core:compute"]
    assert manifest.uncertainties == ()


def test_kind_change_is_captured(tmp_path: Path):
    """函数改种类（def → @staticmethod）时仍按基线路径找到旧实现。"""
    repo = _new_repo(tmp_path)
    _commit_pair(
        repo,
        {
            "src/app/core.py": "class C:\n    def f(self):\n        return 1\n\n"
            "def call():\n    return C().f()\n"
        },
        {
            "src/app/core.py": "class C:\n    @staticmethod\n    def f():\n        return 2\n\n"
            "def call():\n    return C.f()\n"
        },
        "base",
    )
    manifest = generate_manifest(repo, "HEAD~1", "HEAD", owner="cust")
    kinds = {u.target: u.kind for u in manifest.units}
    assert kinds["app.core:C.f"] == "staticmethod"


def test_unrelated_added_and_deleted_files_are_not_paired(tmp_path: Path):
    """删一个文件、加一个名字不同的文件，不能被当成重命名。"""
    repo = _new_repo(tmp_path)
    (repo / "src" / "app" / "old.py").write_text("def alpha(x):\n    return x\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    (repo / "src" / "app" / "old.py").unlink()
    (repo / "src" / "app" / "new.py").write_text("def beta(x):\n    return x\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "replace")
    manifest = generate_manifest(repo, "HEAD~1", "HEAD", owner="cust")
    assert manifest.units == ()


def test_heavily_edited_rename_is_paired_by_symbol(tmp_path: Path):
    """改动幅度大到 git 认不出重命名时，按同名定义配对。"""
    repo = _new_repo(tmp_path)
    (repo / "src" / "app" / "core.py").write_text(
        "def alpha(x):\n    return x\n\ndef beta(x):\n    return x\n", encoding="utf-8"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    (repo / "src" / "app" / "core.py").rename(repo / "src" / "app" / "engine.py")
    (repo / "src" / "app" / "engine.py").write_text(
        "def alpha(x):\n    return x * 5\n\ndef beta(x):\n    return x * 7\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "rename+edit")
    manifest = generate_manifest(repo, "HEAD~1", "HEAD", owner="cust")
    assert sorted(u.target for u in manifest.units) == ["app.engine:alpha", "app.engine:beta"]
