"""从 git commit 范围生成清单，并在基线环境里应用。

    python -m examples.from_git.run

脚本自己造一个临时 git 仓库，不依赖本仓库历史。
"""

from __future__ import annotations

import importlib
import subprocess
import sys
import tempfile
from pathlib import Path

from funcpatch import Registry, generate_manifest

BASE = """BASE = 1


def helper(x):
    return x + BASE


def compute(x):
    return helper(x) + 1
"""

HEAD = """BASE = 1


def helper(x):
    return x + BASE


def compute(x):
    return helper(x) * 10
"""


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        repo = root / "repo"
        (repo / "src" / "app").mkdir(parents=True)
        (repo / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
        (repo / "src" / "app" / "core.py").write_text(BASE, encoding="utf-8")
        _git(repo, "init", "-q")
        _git(repo, "config", "user.email", "demo@example.com")
        _git(repo, "config", "user.name", "demo")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "base")

        (repo / "src" / "app" / "core.py").write_text(HEAD, encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "head")

        manifest = generate_manifest(repo, "HEAD~1", "HEAD", owner="client")
        print("单元:", [unit.target for unit in manifest.units])
        assert [unit.target for unit in manifest.units] == ["app.core:compute"]

        # 部署环境：只放基线版本的源码
        deploy = root / "deploy"
        (deploy / "app").mkdir(parents=True)
        (deploy / "app" / "__init__.py").write_text("", encoding="utf-8")
        (deploy / "app" / "core.py").write_text(BASE, encoding="utf-8")
        sys.path.insert(0, str(deploy))
        try:
            core = importlib.import_module("app.core")
            before = core.compute(1)
            print("补丁前:", before)
            assert before == 3  # helper(1) + 1

            registry = Registry(manifest, selected_owner="client", strict=True)
            assert registry.apply()
            print("补丁后:", core.compute(1))
            assert core.compute(1) == 20  # helper(1) * 10

            registry.revert_all()
            print("回滚后:", core.compute(1))
            assert core.compute(1) == before
        finally:
            sys.path.remove(str(deploy))
            for name in [n for n in sys.modules if n == "app" or n.startswith("app.")]:
                del sys.modules[name]

    print("git 生成示例通过。")


if __name__ == "__main__":
    main()
