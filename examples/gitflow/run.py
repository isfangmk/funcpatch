"""用 CLI 从 git 范围生成清单，再应用到基线环境并回滚。

运行：``python -m examples.gitflow.run``

示例在 ``.tmp`` 下创建临时 git 仓库与基线运行目录，不依赖本仓库历史。
"""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

from funcpatch import PatchManifest, Registry, claims_snapshot
from funcpatch.cli import main as cli_main

BASE_RATES = """
TARIFF_LABEL = "standard"


def surcharge(weight: float) -> float:
    return round(weight * 0.5, 2)
"""

HEAD_RATES = """
TARIFF_LABEL = "express"


def surcharge(weight: float) -> float:
    return round(weight * 0.8, 2)
"""

BASE_ORDERS = """
from .rates import surcharge


def total(quantity: int, unit_price: float, weight: float) -> float:
    return round(quantity * unit_price + surcharge(weight), 2)


def legacy(quantity: int) -> float:
    return round(quantity * 1.0, 2)
"""

HEAD_ORDERS = """
from .rates import surcharge


def packing(quantity: int) -> float:
    return 2.5 if quantity >= 3 else 0.0


def total(quantity: int, unit_price: float, weight: float) -> float:
    return round(quantity * unit_price * 1.1 + surcharge(weight) + packing(quantity), 2)


def legacy(quantity: int) -> float:
    return round(getattr(quantity, "value", quantity) + 0.5, 2)
"""


def _write(path: Path, source: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source).lstrip("\n"), encoding="utf-8", newline="\n")


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return completed.stdout.strip()


def _build_repo(repo: Path) -> str:
    _write(repo / "warehouse" / "__init__.py", "")
    _write(repo / "warehouse" / "rates.py", BASE_RATES)
    _write(repo / "warehouse" / "orders.py", BASE_ORDERS)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "examples@example.invalid")
    _git(repo, "config", "user.name", "Examples")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "baseline")
    base_commit = _git(repo, "rev-parse", "HEAD")

    _write(repo / "warehouse" / "rates.py", HEAD_RATES)
    _write(repo / "warehouse" / "orders.py", HEAD_ORDERS)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "customization")
    return base_commit


def _write_baseline(root: Path) -> None:
    _write(root / "warehouse" / "__init__.py", "")
    _write(root / "warehouse" / "rates.py", BASE_RATES)
    _write(root / "warehouse" / "orders.py", BASE_ORDERS)


def _forget_package(name: str) -> None:
    prefix = f"{name}."
    for module_name in list(sys.modules):
        if module_name == name or module_name.startswith(prefix):
            del sys.modules[module_name]
    importlib.invalidate_caches()


def main() -> None:
    scratch = Path(".tmp")
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="funcpatch-gitflow-", dir=scratch) as raw:
        root = Path(raw)
        repo = root / "repo"
        base_commit = _build_repo(repo)
        manifest_path = root / "manifest.json"

        code = cli_main(
            [
                "manifest",
                "--repo",
                str(repo),
                "--base",
                base_commit,
                "--head",
                "HEAD",
                "--owner",
                "custom",
                "--out",
                str(manifest_path),
            ]
        )
        assert code == 0
        manifest = PatchManifest.from_dict(json.loads(manifest_path.read_text(encoding="utf-8")))
        print("生成单元 :", [f"{u.target} [{u.kind}]" for u in manifest.units])
        print("盲区记录 :", [f"{item.kind}@{item.site}" for item in manifest.uncertainties])

        baseline_root = root / "baseline"
        _write_baseline(baseline_root)
        sys.path.insert(0, str(baseline_root))
        importlib.invalidate_caches()
        try:
            orders = importlib.import_module("warehouse.orders")
            rates = importlib.import_module("warehouse.rates")
            print("基线结果 :", orders.total(4, 10, 5), rates.surcharge(5), orders.legacy(3))

            code = cli_main(["check", "--manifest", str(manifest_path), "--owner", "custom"])
            assert code == 0
            assert orders.total(4, 10, 5) == 42.5
            assert orders.legacy(3) == 3.0

            registry = Registry(manifest, selected_owner="custom", strict=True)
            assert registry.apply()
            print("生效结果 :", orders.total(4, 10, 5), rates.surcharge(5), orders.legacy(3))
            print("占用快照 :", claims_snapshot())
            assert orders.total(4, 10, 5) == 50.5
            assert rates.surcharge(5) == 4.0
            assert orders.legacy(3) == 3.5

            assert registry.revert_all() == len(manifest.units)
            print("回滚结果 :", orders.total(4, 10, 5), rates.surcharge(5), orders.legacy(3))
            assert orders.total(4, 10, 5) == 42.5
            assert orders.legacy(3) == 3.0
        finally:
            _forget_package("warehouse")
            sys.path.remove(str(baseline_root))


if __name__ == "__main__":
    main()
