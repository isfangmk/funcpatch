"""git 交互：从 git 对象静态读源码，不 import 目标代码。

commit-gen 的输入是 base/head 两个 revision 的源码树，全程只读 blob，
不执行目标 commit 的任何代码，避免副作用。
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ChangedFile:
    """一个改动文件及其状态。"""

    status: str  # M / A / D / R
    path: str  # head 侧路径
    base_path: str | None  # rename 时的旧路径；A/D 为 None


def git(repo: Path, *args: str) -> str:
    """执行 git 命令，返回 stdout。

    非 UTF-8 blob 用 replace 解码，避免单个文件让整个分析崩溃；
    解码出的替代字符会让后续 AST/CST 解析失败，按解析失败跳过。
    """
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    ).stdout


def rev_exists(repo: Path, rev: str) -> bool:
    """revision 是否存在（提交、tag、分支等均可）。"""
    result = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return result.returncode == 0


def changed_files(repo: Path, base: str, head: str) -> tuple[ChangedFile, ...]:
    """列出 (base, head] 范围的改动文件，含 rename 检测。

    rename 相似度阈值取 50%（git 默认值）：既识别真实重命名，
    又不会把只有部分相同行数的独立文件误判为重命名。
    """
    lines = git(repo, "diff", "--name-status", "-M50%", f"{base}..{head}", "--").splitlines()
    result: list[ChangedFile] = []
    for line in lines:
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        status = parts[0]
        if status.startswith("R"):
            result.append(ChangedFile(status=status, path=parts[2], base_path=parts[1]))
        elif status == "M":
            result.append(ChangedFile(status=status, path=parts[1], base_path=parts[1]))
        else:
            result.append(ChangedFile(status=status, path=parts[1], base_path=None))
    return tuple(result)


def read_blob(repo: Path, rev: str, path: str) -> str | None:
    """读取某 revision 的源码 blob；路径不存在返回 None。"""
    try:
        return git(repo, "show", f"{rev}:{path}")
    except subprocess.CalledProcessError:
        return None


def module_name(file: str) -> str:
    """从 python 文件路径推断点分模块名。"""
    path = file.replace("\\", "/")
    for prefix in ("src/", "lib/"):
        if path.startswith(prefix):
            path = path[len(prefix) :]
            break
    if not path.endswith(".py"):
        return ""
    path = path[:-3]
    parts = path.split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts or any(not p.isidentifier() for p in parts):
        return ""
    return ".".join(parts)


def is_source(file: str) -> bool:
    """是否是部署目标源码（排除测试/文档/示例）。"""
    excluded = ("tests/", "test/", "docs/", "examples/", "scripts/")
    return file.endswith(".py") and not file.startswith(excluded) and "/tests/" not in file
