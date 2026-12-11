"""发布工具的回归测试：从 CHANGELOG 提取版本条目。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tools.changelog_section import extract

REPO_ROOT = Path(__file__).resolve().parent.parent

CHANGELOG = """# Changelog

## [0.2.0] - 2026-02-01

一句引言。

### 新增

- 第二版的新能力。

### 修复

- 第二版的修复。

## [0.1.0] - 2026-01-01

首个版本。

### 新增

- 第一版的能力。

[0.1.0]: https://example.com/0.1.0
[0.2.0]: https://example.com/0.2.0
"""


def test_extract_full_section():
    section = extract("0.2.0", CHANGELOG)
    assert section.startswith("## [0.2.0]")
    assert "### 新增" in section and "### 修复" in section
    assert "第一版的能力" not in section
    assert "https://example.com" not in section


def test_extract_summary_keeps_first_subsection():
    section = extract("0.2.0", CHANGELOG, summary=True)
    assert "第二版的新能力" in section
    assert "第二版的修复" not in section


def test_extract_last_version_strips_link_definitions():
    assert extract("0.1.0", CHANGELOG).strip().endswith("- 第一版的能力。")


def test_extract_missing_version():
    with pytest.raises(KeyError, match="0.9.0"):
        extract("0.9.0", CHANGELOG)


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    # 子进程输出的中文按 UTF-8 编码：Windows 默认代码页解码会失败。
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    return subprocess.run(
        [sys.executable, "tools/changelog_section.py", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    )


def _current_version() -> str:
    """包版本号：CLI 必须能从 CHANGELOG 里取出它。"""
    import funcpatch

    return funcpatch.__version__


def test_cli_reads_repository_changelog():
    """CLI 能从仓库的 CHANGELOG 里取出当前版本的条目。"""
    version = _current_version()
    result = _run(version)
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith(f"## [{version}]")
    assert "funcpatch manifest" in result.stdout

    missing = _run("9.9.9")
    assert missing.returncode == 1
    assert "9.9.9" in missing.stderr


def test_cli_requires_exactly_one_version():
    assert _run().returncode == 2
    assert _run("0.1.0", "0.2.0").returncode == 2
