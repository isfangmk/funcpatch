"""新架构端到端测试：commit 范围 -> PatchManifest -> apply/revert。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import funcpatch  # noqa: E402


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
    """造一个最小真实 git 仓库：含间接依赖链 A→B→C。"""
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q")
    _git(r, "config", "user.email", "t@t")
    _git(r, "config", "user.name", "t")
    (r / "src").mkdir()
    (r / "src" / "app").mkdir()
    (r / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
    (r / "src" / "app" / "core.py").write_text(
        "BASE = 1\n\n"
        "def c(x):\n    return x + BASE\n\n"
        "def b(x):\n    return c(x) + 2\n\n"
        "def a(x):\n    return b(x) + 1\n",
        encoding="utf-8",
    )
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "base")
    # 改 a 与 c，b 未改 —— 检验间接链 A→B→C 中 C 是否被打包
    (r / "src" / "app" / "core.py").write_text(
        "BASE = 1\n\n"
        "def c(x):\n    return x + BASE + 100\n\n"
        "def b(x):\n    return c(x) + 2\n\n"
        "def a(x):\n    return b(x) + 10\n",
        encoding="utf-8",
    )
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "change a and c")
    return r


def test_manifest_has_changed_units(repo: Path):
    base = _git(repo, "rev-parse", "HEAD~1").strip()
    head = _git(repo, "rev-parse", "HEAD").strip()
    m = funcpatch.generate_manifest(repo, base, head, owner="cust")
    names = {u.qualname for u in m.units}
    assert "a" in names and "c" in names
    assert "b" not in names  # b 未改


def test_manifest_closure_includes_indirect_dep(repo: Path):
    """间接链：a 依赖 b，b 依赖 c —— c 必须进 a 的依赖闭包。"""
    base = _git(repo, "rev-parse", "HEAD~1").strip()
    head = _git(repo, "rev-parse", "HEAD").strip()
    m = funcpatch.generate_manifest(repo, base, head, owner="cust")
    a = next(u for u in m.units if u.qualname == "a")
    dep_names = {d.name for d in a.deps}
    assert "b" in dep_names
    assert "c" in dep_names  # 传递闭包，不是只直接依赖


def test_manifest_payload_preserves_source(repo: Path):
    base = _git(repo, "rev-parse", "HEAD~1").strip()
    head = _git(repo, "rev-parse", "HEAD").strip()
    m = funcpatch.generate_manifest(repo, base, head, owner="cust")
    a = next(u for u in m.units if u.qualname == "a")
    assert "return b(x) + 10" in a.payload
    assert a.expect_base_hash and a.replacement_hash


def test_registry_apply_and_revert(repo: Path, tmp_path: Path, monkeypatch):
    """端到端：基线环境 apply 补丁 -> 行为变化 -> revert 恢复。"""
    base = _git(repo, "rev-parse", "HEAD~1").strip()
    head = _git(repo, "rev-parse", "HEAD").strip()
    m = funcpatch.generate_manifest(repo, base, head, owner="cust")

    deploy = tmp_path / "deploy"
    deploy.mkdir()
    (deploy / "app").mkdir()
    (deploy / "app" / "__init__.py").write_text("", encoding="utf-8")
    (deploy / "app" / "core.py").write_text(
        _git(repo, "show", f"{base}:src/app/core.py"), encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(deploy))
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            del sys.modules[name]
    import app.core as core

    before = core.a(1)
    reg = funcpatch.Registry(m)
    assert reg.validate() == []
    assert reg.apply() is True
    after = core.a(1)
    assert after != before
    assert reg.revert_all() > 0
    assert core.a(1) == before
