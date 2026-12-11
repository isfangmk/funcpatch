"""测试夹具：在临时目录里造一个真实的主分支模块与补丁插件。

@patch 装饰器在模块导入时执行，需要 import 目标模块来锚定基线；因此夹具在
导入前把源码写好，导入后用 manifest() 生成清单。
"""

from __future__ import annotations

import importlib
import linecache
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from funcpatch import Registry, manifest_from_functions


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """临时工作目录：加入 sys.path，并清掉 funcpatch 的进程级状态。"""
    monkeypatch.syspath_prepend(str(tmp_path))
    yield tmp_path
    # 移除本次从临时目录导入的全部模块：跨测试残留的同名模块会指向旧目录。
    root = str(tmp_path).lower()
    for name, module in list(sys.modules.items()):
        file = getattr(module, "__file__", None)
        if file and str(file).lower().startswith(root):
            del sys.modules[name]
    import funcpatch.loader as loader
    import funcpatch.registry as registry

    loader.shutdown()
    # 失败测试的 traceback 会让注册表继续存活，占用随之保留；测试之间必须清空。
    with registry._CLAIM_LOCK:
        registry._CLAIMS.clear()


def write(workspace: Path, name: str, source: str) -> None:
    (workspace / f"{name}.py").write_text(source, encoding="utf-8")


def load(name: str):
    """导入（或重新导入）一个临时模块。

    连同父包与子模块一起从 sys.modules 移除：父包的 __path__ 指向旧目录，
    子模块可能还留着改写前的版本，不移除就会拿到旧代码。同一秒内改写且长度
    不变的文件会命中旧的 .pyc，这里一并清掉。
    """
    stale_names = {
        key
        for key in sys.modules
        if key == name or key.startswith(f"{name}.") or name.startswith(f"{key}.")
    }
    for key in sorted(stale_names, key=len, reverse=True):
        module = sys.modules.pop(key, None)
        file = getattr(module, "__file__", None)
        if file:
            linecache.checkcache(file)
            cache = Path(file).parent / "__pycache__"
            if cache.is_dir():
                for stale in cache.glob(f"{Path(file).stem}.*.pyc"):
                    stale.unlink(missing_ok=True)
    importlib.invalidate_caches()
    return importlib.import_module(name)


def manifest_of(module, **kwargs):
    """插件模块 → 清单。"""
    return manifest_from_functions(module, **kwargs)


def applied(manifest, owner: str = "") -> Registry:
    """strict 模式的注册表：失败时直接抛异常，测试里不吞错。"""
    return Registry(manifest, selected_owner=owner, strict=True)
