"""评审问题的回归测试：审计并发去重、发现去重与 owner 校验。"""

from __future__ import annotations

import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from funcpatch import audit, discovery, validate_all, validate_manifest  # noqa: E402
from funcpatch._manifest import PatchManifest  # noqa: E402
from funcpatch.audit import AuditReport  # noqa: E402


@dataclass
class _CountingLogger:
    """记录 info 调用次数与并发峰值，用于暴露重复输出。"""

    lock: threading.Lock = None  # type: ignore[assignment]
    entered: threading.Event = None  # type: ignore[assignment]
    release: threading.Event = None  # type: ignore[assignment]
    calls: int = 0
    active: int = 0
    peak: int = 0

    def __post_init__(self) -> None:
        self.lock = threading.Lock()
        self.entered = threading.Event()
        self.release = threading.Event()

    def info(self, *_args: object, **_kwargs: object) -> None:
        with self.lock:
            self.calls += 1
            self.active += 1
            self.peak = max(self.peak, self.active)
        self.entered.set()
        self.release.wait(2)
        with self.lock:
            self.active -= 1

    def warning(self, *_args: object, **_kwargs: object) -> None:
        pass

    def error(self, *_args: object, **_kwargs: object) -> None:
        pass


def test_audit_log_no_duplicate_under_concurrency(monkeypatch):
    """并发 log 时同一条目只能输出一次。"""
    report = AuditReport()
    report.entries.append({"owner": "a", "target": "m:f"})

    spy = _CountingLogger()
    monkeypatch.setattr(audit, "logger", spy)

    def run_log() -> None:
        report.log()

    threads = [threading.Thread(target=run_log) for _ in range(4)]
    for thread in threads:
        thread.start()
    assert spy.entered.wait(2)
    # 留出窗口：竞态版本会在持锁输出之外让其它线程读到同一快照并重复输出。
    time.sleep(0.05)
    spy.release.set()
    for thread in threads:
        thread.join(5)

    assert spy.calls == 1, "并发 log 导致同一条目被输出多次"
    assert spy.peak == 1, "日志输出未与游标推进处于同一临界区"
    assert report.log() == 0


def test_discover_all_dedups_by_identity(monkeypatch):
    """目录与 entry point 返回的同一实例只保留一份，顺序不变。"""
    first = PatchManifest(owner="a")
    second = PatchManifest(owner="b")
    third = PatchManifest(owner="c")

    def fake_directory(package: str = "funcpatch.patches", recursive: bool = False):
        return [first, second, first]

    def fake_entry_points(group: str = discovery.ENTRY_POINT_GROUP):
        return [second, third, first]

    monkeypatch.setattr(discovery, "discover_from_directory", fake_directory)
    monkeypatch.setattr(discovery, "discover_from_entry_points", fake_entry_points)

    result = discovery.discover_all()
    assert [id(m) for m in result] == [id(first), id(second), id(third)]


def test_discover_directory_records_package_init_failure(tmp_path, monkeypatch):
    """包 __init__.py 抛出非 ModuleNotFoundError 时记录失败而非向外传播。"""
    monkeypatch.syspath_prepend(str(tmp_path))
    name = "broken_init_pkg"
    pkg = tmp_path / name
    pkg.mkdir()
    (pkg / "__init__.py").write_text("raise RuntimeError('init boom')\n", encoding="utf-8")
    sys.modules.pop(name, None)
    discovery.reset_discovery_failures()

    assert discovery.discover_from_directory(name) == []
    failures = discovery.discovery_failures()
    assert any(f["source"] == name and "RuntimeError" in f["reason"] for f in failures)
    sys.modules.pop(name, None)


def test_validate_manifest_owner_mismatch():
    """指定 owner 时校验归属不一致；不指定时保持兼容。"""
    manifest = PatchManifest(owner="client_a")

    mismatch = validate_manifest(manifest, owner="client_b")
    assert not mismatch.ok
    assert any("owner mismatch" in problem for problem in mismatch.problems)

    assert validate_manifest(manifest).ok

    results = validate_all([manifest, PatchManifest(owner="client_b")], owner="client_b")
    assert not results[0].ok
    assert results[1].ok


def test_validate_cli_owner_option():
    """validate 子命令接受 --owner，缺省为空。"""
    from funcpatch.cli import build_parser

    parser = build_parser()
    args = parser.parse_args(["validate", "--manifest", "m.json", "--owner", "client_b"])
    assert args.owner == "client_b"

    args_default = parser.parse_args(["validate", "--manifest", "m.json"])
    assert args_default.owner == ""


if __name__ == "__main__":
    pytest.main([__file__])
