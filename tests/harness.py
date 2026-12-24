"""测试基础设施：临时模块工作区、git 仓库与声明清单快捷方式。"""

from __future__ import annotations

import importlib
import linecache
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any


def _put(path: Path, source: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source).lstrip("\n"), encoding="utf-8", newline="\n")
    return path


class Lab:
    """把临时目录包装成可重复导入的模块环境。"""

    def __init__(self, root: Path) -> None:
        self.root = root

    def write(self, dotted_name: str, source: str) -> Path:
        parts = dotted_name.split(".")
        base = self.root.joinpath(*parts[:-1])
        base.mkdir(parents=True, exist_ok=True)
        for depth in range(1, len(parts)):
            init = self.root.joinpath(*parts[:depth]) / "__init__.py"
            if not init.exists():
                init.write_text("", encoding="utf-8", newline="\n")
        return _put(base / f"{parts[-1]}.py", source)

    def forget(self, name: str) -> None:
        prefix = f"{name}."
        for key, module in list(sys.modules.items()):
            if key != name and not key.startswith(prefix):
                continue
            file = getattr(module, "__file__", None)
            if file:
                linecache.checkcache(file)
                cache = Path(file).parent / "__pycache__"
                if cache.is_dir():
                    for compiled in cache.glob(f"{Path(file).stem}.*.pyc"):
                        compiled.unlink(missing_ok=True)
            sys.modules.pop(key, None)
        importlib.invalidate_caches()

    def load(self, name: str) -> Any:
        self.forget(name)
        importlib.invalidate_caches()
        return importlib.import_module(name)

    def _under_root(self, module: Any, root: str) -> bool:
        file = getattr(module, "__file__", None)
        if file and str(Path(file)).lower().startswith(root):
            return True
        paths = getattr(module, "__path__", None)
        if paths is not None:
            return any(str(Path(path)).lower().startswith(root) for path in paths)
        return False

    def cleanup(self) -> None:
        root = str(self.root).lower()
        for key, module in list(sys.modules.items()):
            if self._under_root(module, root):
                sys.modules.pop(key, None)
        importlib.invalidate_caches()


class GitRepo:
    """在临时目录里搭建最小 git 仓库。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.mkdir(parents=True, exist_ok=True)
        self.run("init", "-q")
        self.run("config", "user.email", "tests@example.com")
        self.run("config", "user.name", "Tests")

    def run(self, *args: str) -> str:
        completed = subprocess.run(
            ["git", *args],
            cwd=str(self.path),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if completed.returncode != 0:
            raise AssertionError(f"git {' '.join(args)} 失败：{completed.stderr}")
        return completed.stdout

    def write(self, relative: str, source: str) -> Path:
        return _put(self.path / relative, source)

    def rename(self, old: str, new: str) -> None:
        target = self.path / new
        target.parent.mkdir(parents=True, exist_ok=True)
        (self.path / old).rename(target)

    def commit(self, message: str) -> str:
        self.run("add", "-A")
        self.run("commit", "-qm", message)
        return self.run("rev-parse", "HEAD").strip()


def declared_manifest(module: Any, *, owner: str = "") -> Any:
    from funcpatch import manifest_from_functions

    return manifest_from_functions(module, owner=owner)


def strict_registry(manifest: Any, *, selected_owner: str = "") -> Any:
    from funcpatch import Registry

    return Registry(manifest, selected_owner=selected_owner, strict=True)
