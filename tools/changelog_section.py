"""从 CHANGELOG.md 提取指定版本的条目，作为 GitHub Release 说明。

用法：
    python tools/changelog_section.py 0.1.0            # 该版本完整条目
    python tools/changelog_section.py 0.1.0 --summary  # 只取标题、引言与第一个小节

输出为 Markdown，可直接作为 Release body。找不到该版本时报错退出。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CHANGELOG = REPO_ROOT / "CHANGELOG.md"

# 一级版本标题，形如 "## [0.1.0] - 2026-12-11"
_VERSION_HEADING = re.compile(r"^## \[(?P<version>[^\]]+)\](?P<rest>.*)$", re.M)
# 二级小节标题
_SECTION_HEADING = re.compile(r"^### ", re.M)
# 文末的版本链接定义行，形如 "[0.1.0]: https://github.com/..."
_LINK_DEFINITION = re.compile(r"^\[[^\]]+\]:\s+\S+.*$\n?", re.M)


def extract(version: str, changelog: str, *, summary: bool = False) -> str:
    """提取某个版本的条目。

    summary=False 时取该版本的全部内容（不含下个版本的标题与文末链接定义）；
    summary=True 时只保留标题、引言与紧随其后的第一个小节。
    """
    matches = list(_VERSION_HEADING.finditer(changelog))
    for index, match in enumerate(matches):
        if match.group("version") != version:
            continue
        start = match.start()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(changelog)
        section = _LINK_DEFINITION.sub("", changelog[start:end]).rstrip() + "\n"
        if not summary:
            return section
        headings = list(_SECTION_HEADING.finditer(section))
        if len(headings) < 2:
            return section
        return section[: headings[1].start()].rstrip() + "\n"
    raise KeyError(f"CHANGELOG.md 中没有版本 {version} 的条目")


def main(argv: list[str]) -> int:
    args = [arg for arg in argv[1:] if not arg.startswith("--")]
    summary = "--summary" in argv
    if len(args) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    version = args[0].lstrip("v")
    try:
        section = extract(version, CHANGELOG.read_text(encoding="utf-8"), summary=summary)
    except (KeyError, OSError) as exc:
        print(f"无法提取版本 {version} 的变更条目：{exc}", file=sys.stderr)
        return 1
    sys.stdout.write(section)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
