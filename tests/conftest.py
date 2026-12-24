"""pytest 夹具：每个用例独享临时模块目录与干净的进程级注册状态。"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tests.harness import Lab

_ENV_KEYS = ("FUNC_PATCH_OWNER", "FUNC_PATCH_ENABLED", "FUNC_PATCH_CONFIG")


@pytest.fixture
def lab(tmp_path, monkeypatch) -> Iterator[Lab]:
    import funcpatch.loader as loader
    import funcpatch.registry as registry

    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    loader.shutdown()
    with registry._CLAIM_LOCK:
        registry._CLAIMS.clear()

    monkeypatch.syspath_prepend(str(tmp_path))
    environment = Lab(tmp_path)
    try:
        yield environment
    finally:
        loader.shutdown()
        with registry._CLAIM_LOCK:
            registry._CLAIMS.clear()
        environment.cleanup()
