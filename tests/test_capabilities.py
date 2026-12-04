"""能力测试：config / audit / validation / transaction / discovery / loader。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import funcpatch  # noqa: E402
from funcpatch import (  # noqa: E402
    AuditReport,
    load_config,
    validate_all,
    validate_manifest,
)
from funcpatch.config import parse_enabled  # noqa: E402
from funcpatch.discovery import (  # noqa: E402
    discovery_failures,
    reset_discovery_failures,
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
def simple_repo(tmp_path: Path) -> tuple[Path, str, str]:
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q")
    _git(r, "config", "user.email", "t@t")
    _git(r, "config", "user.name", "t")
    (r / "src").mkdir()
    (r / "src" / "app").mkdir()
    (r / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
    (r / "src" / "app" / "core.py").write_text(
        "def compute(x):\n    return x + 1\n", encoding="utf-8"
    )
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "base")
    base = _git(r, "rev-parse", "HEAD").strip()
    (r / "src" / "app" / "core.py").write_text(
        "def compute(x):\n    return x + 2\n", encoding="utf-8"
    )
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "change")
    head = _git(r, "rev-parse", "HEAD").strip()
    return r, base, head


def test_config_toml_default_owner(monkeypatch, tmp_path):
    cfg_file = tmp_path / "funcpatch.toml"
    cfg_file.write_text('[funcpatch.default]\nowner = "default_owner"\n', encoding="utf-8")
    monkeypatch.setenv("FUNC_PATCH_OWNER", "env_owner")
    cfg = load_config(cfg_file)
    assert cfg.default_owner == "default_owner"


def test_config_env_only(monkeypatch, tmp_path):
    monkeypatch.setenv("FUNC_PATCH_OWNER", "env_owner")
    monkeypatch.delenv("FUNC_PATCH_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    cfg = load_config()
    assert cfg.default_owner == "env_owner"


def test_parse_enabled():
    assert parse_enabled("false") is False
    assert parse_enabled("true") is True
    assert parse_enabled("") is False


def test_audit_incremental():
    report = AuditReport()
    report.entries.append({"owner": "a", "target": "m:f"})
    assert report.log() == 1
    assert report.log() == 0
    assert len(report.to_dict()["entries"]) == 1


def test_validate_manifest(simple_repo):
    repo, base, head = simple_repo
    m = funcpatch.generate_manifest(repo, base, head)
    result = validate_manifest(m)
    assert result.ok
    assert validate_all([m])[0].ok


def test_transaction_rolls_back_on_exception(simple_repo, tmp_path, monkeypatch):
    repo, base, head = simple_repo
    m = funcpatch.generate_manifest(repo, base, head)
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

    reg = funcpatch.Registry(m)
    before = core.compute(1)
    with pytest.raises(RuntimeError):
        with reg.transaction():
            reg.apply()
            raise RuntimeError("boom")
    assert core.compute(1) == before


def test_discovery_failure_visible(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    pkg = tmp_path / "bad_pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "bad.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
    reset_discovery_failures()
    funcpatch.discovery.discover_from_directory("bad_pkg")
    failures = discovery_failures()
    assert any("bad" in f["source"] for f in failures)


def test_owner_mismatch_rejected(simple_repo):
    repo, base, head = simple_repo
    m = funcpatch.generate_manifest(repo, base, head, owner="client_a")
    reg = funcpatch.Registry(m, owner="client_b")
    problems = reg.validate()
    assert any("owner mismatch" in p for p in problems)


def test_audit_records_apply(simple_repo, tmp_path, monkeypatch):
    repo, base, head = simple_repo
    m = funcpatch.generate_manifest(repo, base, head, owner="cust")
    deploy = tmp_path / "deploy2"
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

    report = AuditReport()
    reg = funcpatch.Registry(m, _audit=report)
    assert reg.apply() is True
    assert len(report.entries) == len(m.units)
    assert report.log() == len(m.units)
    reg.revert_all()


def test_property_getter_patch_preserves_setter(tmp_path, monkeypatch):
    """property getter 改动只替换 getter，保留 setter；回滚恢复原值。"""
    repo = tmp_path / "prop_repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "src").mkdir()
    (repo / "src" / "app").mkdir()
    (repo / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "app" / "models.py").write_text(
        "class Token:\n"
        "    @property\n"
        "    def value(self):\n"
        "        return self._value\n"
        "    @value.setter\n"
        "    def value(self, v):\n"
        "        self._value = v\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "app" / "models.py").write_text(
        "class Token:\n"
        "    @property\n"
        "    def value(self):\n"
        "        return self._value + 100\n"
        "    @value.setter\n"
        "    def value(self, v):\n"
        "        self._value = v\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change getter")
    head = _git(repo, "rev-parse", "HEAD").strip()

    m = funcpatch.generate_manifest(repo, base, head, owner="cust")
    unit = next(u for u in m.units if u.qualname == "Token.value")
    assert unit.locator.descriptor_kind == "property_get"

    deploy = tmp_path / "prop_deploy"
    deploy.mkdir()
    (deploy / "app").mkdir()
    (deploy / "app" / "__init__.py").write_text("", encoding="utf-8")
    (deploy / "app" / "models.py").write_text(
        _git(repo, "show", f"{base}:src/app/models.py"), encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(deploy))
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            del sys.modules[name]
    import app.models as models

    t = models.Token()
    t.value = 5
    before = t.value
    reg = funcpatch.Registry(m, strict=True)
    assert reg.apply() is True
    t2 = models.Token()
    t2.value = 5
    assert t2.value == before + 100
    reg.revert_all()
    t3 = models.Token()
    t3.value = 5
    assert t3.value == before


def test_lru_cache_decorator_preserved(tmp_path, monkeypatch):
    """非描述符装饰器保留：lru_cache 补丁生效且 cache_info 可用。"""
    repo = tmp_path / "lru_repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "src").mkdir()
    (repo / "src" / "app").mkdir()
    (repo / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "app" / "cache.py").write_text(
        "from functools import lru_cache\n\n@lru_cache(maxsize=128)\ndef expensive(n):\n    return n * 2\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "app" / "cache.py").write_text(
        "from functools import lru_cache\n\n@lru_cache(maxsize=256)\ndef expensive(n):\n    return n * 3\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change")
    head = _git(repo, "rev-parse", "HEAD").strip()

    m = funcpatch.generate_manifest(repo, base, head, owner="cust")
    unit = next(u for u in m.units if u.qualname == "expensive")
    assert "@lru_cache" in unit.payload

    deploy = tmp_path / "lru_deploy"
    deploy.mkdir()
    (deploy / "app").mkdir()
    (deploy / "app" / "__init__.py").write_text("", encoding="utf-8")
    (deploy / "app" / "cache.py").write_text(
        _git(repo, "show", f"{base}:src/app/cache.py"), encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(deploy))
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            del sys.modules[name]
    import app.cache as cache

    assert cache.expensive(5) == 10
    reg = funcpatch.Registry(m, strict=True)
    assert reg.apply() is True
    assert cache.expensive(5) == 15
    assert hasattr(cache.expensive, "cache_info")
    reg.revert_all()


def test_cross_module_external_hash_rejects_drift(tmp_path, monkeypatch):
    """跨模块 by-reference 依赖 hash 校验：目标 helper 变化时拒绝。"""
    repo = tmp_path / "cross_repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "src").mkdir()
    (repo / "src" / "app").mkdir()
    (repo / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "app" / "helpers.py").write_text(
        "def helper(x):\n    return x + 1\n", encoding="utf-8"
    )
    (repo / "src" / "app" / "core.py").write_text(
        "from app.helpers import helper\n\ndef compute(x):\n    return helper(x) * 2\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "app" / "core.py").write_text(
        "from app.helpers import helper\n\ndef compute(x):\n    return helper(x) * 3\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change compute")
    head = _git(repo, "rev-parse", "HEAD").strip()

    m = funcpatch.generate_manifest(repo, base, head, owner="cust")
    assert len(m.externals) == 1
    assert m.externals[0].external_id == "app.helpers:helper"

    deploy = tmp_path / "cross_deploy"
    deploy.mkdir()
    (deploy / "app").mkdir()
    (deploy / "app" / "__init__.py").write_text("", encoding="utf-8")
    (deploy / "app" / "core.py").write_text(
        _git(repo, "show", f"{base}:src/app/core.py"), encoding="utf-8"
    )
    # 目标环境 helper 被改（主干自己迭代）
    (deploy / "app" / "helpers.py").write_text(
        "def helper(x):\n    return x + 999\n", encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(deploy))
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            del sys.modules[name]

    reg = funcpatch.Registry(m, strict=True)
    from funcpatch.exceptions import PatchRejectedError

    with pytest.raises(PatchRejectedError, match="外部依赖 hash mismatch"):
        reg.apply()


def test_class_method_dependency_closure(tmp_path):
    """类方法调用的模块函数必须进入依赖闭包（路径空间一致）。"""

    src = (
        "def compute(x): return x\n"
        "def helper(x): return x\n"
        "class Service:\n"
        "    def process(self, x):\n"
        "        return compute(x) + helper(x)\n"
    )
    edges, _ = funcpatch.analyze_dependencies(src)
    assert "Service.process" in edges
    closure = funcpatch.transitive_closure(edges, ("Service.process",))
    assert "compute" in closure and "helper" in closure


def test_same_name_param_not_counted_as_dependency():
    """与模块函数同名的参数不算依赖。"""
    src = "def helper(x): return x\ndef compute(helper):\n    return helper(1)\n"
    edges, _ = funcpatch.analyze_dependencies(src)
    assert "helper" not in edges.get("compute", ())


def test_canonical_hash_ignores_docstring_indent():
    """docstring 续行缩进不规则时，生成期与运行期 hash 口径一致。"""
    from funcpatch._hash import canonical_hash

    gen = 'def f(self):\n    """Summary.\n\n    Body.\n        """\n    return 2\n'
    runtime = '    def f(self):\n        """Summary.\n\n    Body.\n        """\n        return 2\n'
    assert canonical_hash(gen) == canonical_hash(runtime)


def test_strict_failure_rolls_back(simple_repo, tmp_path, monkeypatch):
    """strict 模式下失败也回滚已应用单元，不留半成品。"""
    from dataclasses import replace as dc_replace

    from funcpatch.exceptions import PatchRejectedError

    repo, base, head = simple_repo
    m = funcpatch.generate_manifest(repo, base, head, owner="cust")
    bad_unit = dc_replace(m.units[0], expect_base_hash="0000000000000000")
    bad_m = dc_replace(m, units=(bad_unit,))

    deploy = tmp_path / "strict_deploy"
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

    reg = funcpatch.Registry(bad_m, strict=True)
    with pytest.raises(PatchRejectedError):
        reg.apply()
    assert len(reg._applied) == 0
    assert funcpatch.claims_snapshot() == {}


def test_manual_plugin_without_commit(tmp_path, monkeypatch):
    """不依赖 commit：@patch 装饰的函数直接生成可部署清单。"""
    plugin_src = tmp_path / "my_plugin_mod.py"
    plugin_src.write_text(
        "from funcpatch import patch, manifest_from_functions\n\n"
        "@patch('app.core:compute', owner='cust')\n"
        "def my_compute(x):\n"
        "    return x * 999\n\n"
        "manifest = manifest_from_functions()\n",
        encoding="utf-8",
    )
    repo = tmp_path / "manual_repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "src").mkdir()
    (repo / "src" / "app").mkdir()
    (repo / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "app" / "core.py").write_text(
        "def compute(x):\n    return x + 1\n", encoding="utf-8"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD").strip()

    deploy = tmp_path / "manual_deploy"
    deploy.mkdir()
    (deploy / "app").mkdir()
    (deploy / "app" / "__init__.py").write_text("", encoding="utf-8")
    (deploy / "app" / "core.py").write_text(
        _git(repo, "show", f"{base}:src/app/core.py"), encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(deploy))
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in list(sys.modules):
        if name == "app" or name.startswith("app.") or name == "my_plugin_mod":
            del sys.modules[name]
    import app.core as core
    import my_plugin_mod

    assert len(my_plugin_mod.manifest.units) == 1
    assert "@patch" not in my_plugin_mod.manifest.units[0].payload
    before = core.compute(5)
    reg = funcpatch.Registry(my_plugin_mod.manifest)
    assert reg.apply() is True
    assert core.compute(5) == before * 999 or core.compute(5) == 4995
    reg.revert_all()
    assert core.compute(5) == before


def test_manual_plugin_can_call_original(tmp_path, monkeypatch):
    """替换函数通过 __funcpatch_original__ 调用主分支原实现。

    每个单元注入独立命名空间，多个单元并存时不会互相覆盖原实现引用。
    """
    plugin_src = tmp_path / "orig_plugin.py"
    plugin_src.write_text(
        "from funcpatch import patch, manifest_from_functions\n\n"
        "@patch('app.core:compute', owner='cust')\n"
        "def my_compute(x):\n"
        "    return __funcpatch_original__(x) * 100 + 1\n\n"
        "@patch('app.core:other', owner='cust')\n"
        "def my_other(x):\n"
        "    return __funcpatch_original__(x) * 100 + 2\n\n"
        "manifest = manifest_from_functions()\n",
        encoding="utf-8",
    )
    deploy = tmp_path / "deploy_orig"
    deploy.mkdir()
    (deploy / "app").mkdir()
    (deploy / "app" / "__init__.py").write_text("", encoding="utf-8")
    (deploy / "app" / "core.py").write_text(
        "def compute(x):\n    return x + 1\n\ndef other(x):\n    return x + 2\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(deploy))
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in list(sys.modules):
        if name == "app" or name.startswith("app.") or name == "orig_plugin":
            del sys.modules[name]
    import app.core as core
    import orig_plugin

    assert len(orig_plugin.manifest.units) == 2
    reg = funcpatch.Registry(orig_plugin.manifest)
    assert reg.apply() is True
    assert core.compute(5) == 601
    assert core.other(5) == 702
    reg.revert_all()
    assert core.compute(5) == 6
    assert core.other(5) == 7


def test_apply_rebinds_from_import_aliases(tmp_path, monkeypatch):
    """补丁必须覆盖已加载模块里指向原实现的 from-import 别名。

    目标模块的属性被替换后，其他模块通过 from-import 绑定的旧引用
    仍指向原对象；补丁应用必须把这些别名一并更新，回滚时还原。
    """
    deploy = tmp_path / "alias_deploy"
    deploy.mkdir()
    (deploy / "app").mkdir()
    (deploy / "app" / "__init__.py").write_text("", encoding="utf-8")
    (deploy / "app" / "store.py").write_text(
        "def finish(task_id):\n    return 'base:' + task_id\n", encoding="utf-8"
    )
    (deploy / "app" / "service.py").write_text(
        "from app.store import finish\n\ndef run(task_id):\n    return finish(task_id)\n",
        encoding="utf-8",
    )
    plugin_src = tmp_path / "alias_plugin.py"
    plugin_src.write_text(
        "from funcpatch import patch, manifest_from_functions\n\n"
        "@patch('app.store:finish', owner='cust', expect_hash='x')\n"
        "def replacement(task_id):\n"
        "    return 'patched:' + __funcpatch_original__(task_id)\n\n"
        "manifest = manifest_from_functions()\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(deploy))
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in list(sys.modules):
        if name == "app" or name.startswith("app.") or name == "alias_plugin":
            del sys.modules[name]
    import alias_plugin
    import app.service as service
    import app.store as store

    # 别名在补丁前就指向同一个原函数
    assert service.finish is store.finish
    before = service.run("t1")
    assert before == "base:t1"

    # expect_hash 用目标真实源码修正后再 apply
    from funcpatch._hash import canonical_hash, source_of

    unit = alias_plugin.manifest.units[0]
    source = source_of(store.finish)
    assert source is not None
    object.__setattr__(unit, "expect_base_hash", canonical_hash(source))
    reg = funcpatch.Registry(alias_plugin.manifest)
    assert reg.apply() is True
    assert store.finish("t1") == "patched:base:t1"
    assert service.finish is store.finish, "from-import 别名未被重绑定"
    assert service.run("t1") == "patched:base:t1"

    reg.revert_all()
    assert service.finish is store.finish
    assert service.run("t1") == "base:t1"
