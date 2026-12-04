"""针对 generator / plugin 审查问题的回归测试。"""

from __future__ import annotations

import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import patch as mock_patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import funcpatch  # noqa: E402
from funcpatch._generator import _imported_symbols  # noqa: E402
from funcpatch._manifest import PatchManifest  # noqa: E402
from funcpatch._plugin import _DECLS_ATTR, manifest_from_functions  # noqa: E402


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
    """最小 git 仓库，提供基础源码与一次提交。"""
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q")
    _git(r, "config", "user.email", "t@t")
    _git(r, "config", "user.name", "t")
    (r / "src" / "app").mkdir(parents=True)
    (r / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
    return r


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD").strip()


def _declaration_module(specs: list[tuple[str, str, str]]) -> types.ModuleType:
    """构造带 @patch 声明的模块；用桩函数源码跳过目标模块导入。"""
    from funcpatch import _hash as hash_module

    module = types.ModuleType("review_plugin")
    for name, target, decl_owner in specs:
        func = types.FunctionType((lambda: 1).__code__, {}, name=name)
        with mock_patch.object(
            hash_module, "source_of", return_value=f"def {name}():\n    return 1\n"
        ):
            unit = funcpatch.SymbolUnit.from_function(
                target.split(":")[0], target.split(":")[1], func, expect_hash="x"
            )
        setattr(func, _DECLS_ATTR, (target, decl_owner, unit))
        setattr(module, name, func)
    return module


# 1. 属性 setter/deleter 改动


def test_setter_only_change_generates_unit(tmp_path: Path, monkeypatch):
    """仅 setter 改动也应产出单元，且 descriptor_kind 为 property_set。"""
    repo = tmp_path / "setter_repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "src" / "app").mkdir(parents=True)
    (repo / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
    base_src = (
        "class Token:\n"
        "    @property\n"
        "    def value(self):\n"
        "        return self._value\n"
        "    @value.setter\n"
        "    def value(self, v):\n"
        "        self._value = v\n"
    )
    (repo / "src" / "app" / "models.py").write_text(base_src, encoding="utf-8")
    base = _commit(repo, "base")
    (repo / "src" / "app" / "models.py").write_text(
        base_src.replace("self._value = v", "self._value = v + 100"), encoding="utf-8"
    )
    head = _commit(repo, "change setter")

    manifest = funcpatch.generate_manifest(repo, base, head, owner="cust")
    assert len(manifest.units) == 1
    unit = manifest.units[0]
    assert unit.qualname == "Token.value"
    assert unit.kind == "property_setter"
    assert unit.locator.descriptor_kind == "property_set"
    assert "@value.setter" not in unit.payload

    deploy = tmp_path / "setter_deploy"
    (deploy / "app").mkdir(parents=True)
    (deploy / "app" / "__init__.py").write_text("", encoding="utf-8")
    (deploy / "app" / "models.py").write_text(base_src, encoding="utf-8")
    monkeypatch.syspath_prepend(str(deploy))
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            del sys.modules[name]
    import app.models as models  # pyright: ignore[reportMissingImports]

    registry = funcpatch.Registry(manifest, strict=True)
    assert registry.apply() is True
    token = models.Token()
    token.value = 5
    assert token.value == 105
    registry.revert_all()


def test_getter_and_setter_change_yields_one_unit(tmp_path: Path):
    """getter 与 setter 同时变化时只产出 getter 单元，属性路径唯一。"""
    repo = tmp_path / "both_repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "src" / "app").mkdir(parents=True)
    (repo / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
    base_src = (
        "class Token:\n"
        "    @property\n"
        "    def value(self):\n"
        "        return self._value\n"
        "    @value.setter\n"
        "    def value(self, v):\n"
        "        self._value = v\n"
    )
    (repo / "src" / "app" / "models.py").write_text(base_src, encoding="utf-8")
    base = _commit(repo, "base")
    head_src = base_src.replace("return self._value", "return self._value + 1").replace(
        "self._value = v", "self._value = v + 1"
    )
    (repo / "src" / "app" / "models.py").write_text(head_src, encoding="utf-8")
    head = _commit(repo, "change both")

    manifest = funcpatch.generate_manifest(repo, base, head, owner="cust")
    assert len(manifest.units) == 1
    assert manifest.units[0].locator.descriptor_kind == "property_get"


def test_deleter_only_change_generates_unit(tmp_path: Path):
    """仅 deleter 改动时产出 property_delete 单元。"""
    repo = tmp_path / "del_repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "src" / "app").mkdir(parents=True)
    (repo / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
    base_src = (
        "class Token:\n"
        "    @property\n"
        "    def value(self):\n"
        "        return self._value\n"
        "    @value.deleter\n"
        "    def value(self):\n"
        "        del self._value\n"
    )
    (repo / "src" / "app" / "models.py").write_text(base_src, encoding="utf-8")
    base = _commit(repo, "base")
    (repo / "src" / "app" / "models.py").write_text(
        base_src.replace("del self._value", "self._value = 0"), encoding="utf-8"
    )
    head = _commit(repo, "change deleter")

    manifest = funcpatch.generate_manifest(repo, base, head, owner="cust")
    assert len(manifest.units) == 1
    assert manifest.units[0].kind == "property_deleter"
    assert manifest.units[0].locator.descriptor_kind == "property_delete"


# 2. import 绑定名、星号导入、相对导入


def test_import_alias_uses_bound_name():
    """from ... import x as h 以绑定名 h 作为外部依赖键。"""
    imported, _ = _imported_symbols("from app.helpers import helper as h\n", "app.core", "app")
    assert imported == {"h": "app.helpers:helper"}


def test_import_star_reports_uncertainty():
    """星号导入产出带 trace_required 策略的 import_star 不确定性。"""
    imported, uncertainties = _imported_symbols("from app.helpers import *\n", "app.core", "app")
    assert imported == {}
    assert len(uncertainties) == 1
    assert uncertainties[0].kind == "import_star"
    assert uncertainties[0].policy == "trace_required"


def test_relative_imports_resolved():
    """相对 import 按当前模块包上下文折算为绝对模块名。"""
    imported, _ = _imported_symbols(
        "from . import hlp\nfrom ..utils import hlp as u\nfrom .helpers import helper as h\n",
        "app.core",
        "app",
    )
    assert imported == {
        "hlp": "app.hlp",
        "u": "utils:hlp",
        "h": "app.helpers:helper",
    }


def test_alias_call_generates_external_ref(tmp_path: Path):
    """core 调用别名 h 时，生成指向 app.helpers:helper 的 ExternalRef。"""
    repo = tmp_path / "alias_repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "src" / "app").mkdir(parents=True)
    (repo / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "app" / "helpers.py").write_text(
        "def helper(x):\n    return x + 1\n", encoding="utf-8"
    )
    (repo / "src" / "app" / "core.py").write_text(
        "from app.helpers import helper as h\n\ndef compute(x):\n    return h(x) * 2\n",
        encoding="utf-8",
    )
    base = _commit(repo, "base")
    (repo / "src" / "app" / "core.py").write_text(
        "from app.helpers import helper as h\n\ndef compute(x):\n    return h(x) * 3\n",
        encoding="utf-8",
    )
    head = _commit(repo, "change")

    manifest = funcpatch.generate_manifest(repo, base, head, owner="cust")
    assert any(e.external_id == "app.helpers:helper" for e in manifest.externals)
    deps = {d.name: d for d in manifest.units[0].deps}
    assert deps["h"].resolution == "by_reference"
    assert deps["h"].target == "app.helpers:helper"


# 3. 同包未改动文件的外部引用


def test_unchanged_same_package_helper_has_external(tmp_path: Path):
    """改动 core 时，未改动的同包 helpers 须生成 ExternalRef 并带 hash。"""
    repo = tmp_path / "cross_repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "src" / "app").mkdir(parents=True)
    (repo / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "app" / "helpers.py").write_text(
        "def hlp(x):\n    return x + 1\n", encoding="utf-8"
    )
    (repo / "src" / "app" / "core.py").write_text(
        "from app.helpers import hlp\n\ndef compute(x):\n    return hlp(x) * 2\n",
        encoding="utf-8",
    )
    base = _commit(repo, "base")
    (repo / "src" / "app" / "core.py").write_text(
        "from app.helpers import hlp\n\ndef compute(x):\n    return hlp(x) * 3\n",
        encoding="utf-8",
    )
    head = _commit(repo, "change")

    manifest = funcpatch.generate_manifest(repo, base, head, owner="cust")
    externals = {e.external_id: e for e in manifest.externals}
    assert "app.helpers:hlp" in externals
    assert externals["app.helpers:hlp"].expect_hash


# 4. 依赖闭包全部按值


def test_closure_deps_all_by_value(tmp_path: Path):
    """传递闭包中的同模块依赖一律按值部署。"""
    repo = tmp_path / "closure_repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "src" / "app").mkdir(parents=True)
    (repo / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "app" / "core.py").write_text(
        "def c(x):\n    return x + 1\n\ndef b(x):\n    return c(x) + 2\n\ndef a(x):\n    return b(x) + 3\n",
        encoding="utf-8",
    )
    base = _commit(repo, "base")
    (repo / "src" / "app" / "core.py").write_text(
        "def c(x):\n    return x + 1\n\ndef b(x):\n    return c(x) + 2\n\ndef a(x):\n    return b(x) + 30\n",
        encoding="utf-8",
    )
    head = _commit(repo, "change only a")

    manifest = funcpatch.generate_manifest(repo, base, head, owner="cust")
    a_unit = next(u for u in manifest.units if u.qualname == "a")
    resolutions = {d.resolution for d in a_unit.deps}
    assert resolutions == {"by_value"}


# 6. revision 校验


def test_equal_refs_rejected(repo: Path):
    """base 与 head 相同时抛出中文 ValueError。"""
    head = _commit(repo, "base")
    with pytest.raises(ValueError, match="不能相同"):
        funcpatch.generate_manifest(repo, head, head)


def test_missing_ref_rejected(repo: Path):
    """不存在的 revision 抛出中文 ValueError。"""
    head = _commit(repo, "base")
    with pytest.raises(ValueError, match="revision 不存在"):
        funcpatch.generate_manifest(repo, head, "no-such-ref")


# 7. rename 阈值


def test_unrelated_files_not_detected_as_rename(tmp_path: Path):
    """仅共享大部分相同行的独立文件不应被误判为重命名。"""
    from funcpatch._git import changed_files

    repo = tmp_path / "rename_repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "src" / "app").mkdir(parents=True)
    (repo / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
    shared = "\n".join(f"line_{i} = {i}" for i in range(100)) + "\n"
    (repo / "src" / "app" / "a.py").write_text(shared + "MARKER_A = 1\n", encoding="utf-8")
    (repo / "src" / "app" / "b.py").write_text(shared + "MARKER_B = 2\n", encoding="utf-8")
    base = _commit(repo, "base")
    (repo / "src" / "app" / "a.py").unlink()
    (repo / "src" / "app" / "b.py").write_text(
        shared + "MARKER_A = 1\n" + "EXTRA = 3\n", encoding="utf-8"
    )
    head = _commit(repo, "delete a, edit b")

    files = changed_files(repo, base, head)
    statuses = {f.status for f in files}
    assert not any(s.startswith("R") for s in statuses)
    assert {f.path for f in files} == {
        "src/app/a.py",
        "src/app/b.py",
    }


# 8. 清单 owner 从声明推导


def test_manifest_owner_derived_from_single_declaration_owner():
    """所有声明同一个 owner 时，清单自动采用该 owner。"""
    module = _declaration_module(
        [("f1", "app.core:a", "client_a"), ("f2", "app.core:b", "client_a")]
    )
    manifest = manifest_from_functions(module)
    assert manifest.owner == "client_a"
    assert len(manifest.units) == 2


def test_mixed_declaration_owners_require_explicit_owner():
    """声明 owner 不一致且未显式指定时拒绝生成清单。"""
    module = _declaration_module(
        [("f1", "app.core:a", "client_a"), ("f2", "app.core:b", "client_b")]
    )
    with pytest.raises(ValueError, match="多个 owner"):
        manifest_from_functions(module)


def test_explicit_owner_filters_and_wins():
    """显式 owner 作为过滤条件并写入清单。"""
    module = _declaration_module(
        [("f1", "app.core:a", "client_a"), ("f2", "app.core:b", "client_b")]
    )
    manifest = manifest_from_functions(module, owner="client_a")
    assert manifest.owner == "client_a"
    assert len(manifest.units) == 1


def test_no_declarations_generates_empty_manifest():
    """无声明时生成空清单且不抛异常。"""
    manifest = manifest_from_functions(types.ModuleType("empty_plugin"))
    assert isinstance(manifest, PatchManifest)
    assert manifest.owner == ""
    assert manifest.units == ()


# 9. 重复目标


def test_duplicate_target_rejected():
    """同一模块两个声明指向同一目标时抛中文 ValueError。"""
    module = _declaration_module(
        [("f1", "app.core:a", "client_a"), ("f2", "app.core:a", "client_a")]
    )
    with pytest.raises(ValueError, match="重复声明"):
        manifest_from_functions(module)
