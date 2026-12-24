"""命令行入口：funcpatch manifest / check / claims。"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from .exceptions import FuncpatchError, ValidationError
from .generator import generate_manifest
from .manifest import PatchManifest
from .registry import Registry, claims_snapshot
from .validation import validate_manifest

logger = logging.getLogger("funcpatch.cli")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="funcpatch", description="补丁清单生成、校验与诊断工具")
    parser.add_argument("-v", "--verbose", action="store_true", help="输出更详细的日志")
    subparsers = parser.add_subparsers(dest="command", required=True)

    manifest_parser = subparsers.add_parser("manifest", help="从 git commit 范围生成清单 JSON")
    manifest_parser.add_argument("--repo", required=True, help="git 仓库路径")
    manifest_parser.add_argument("--base", required=True, help="基线 commit")
    manifest_parser.add_argument("--head", required=True, help="定制 commit")
    manifest_parser.add_argument("--owner", required=True, help="清单 owner")
    manifest_parser.add_argument("--out", required=True, help="输出清单文件路径")

    check_parser = subparsers.add_parser("check", help="只读校验清单是否可应用")
    check_parser.add_argument("--manifest", required=True, help="清单 JSON 路径")
    check_parser.add_argument("--owner", default="", help="期望的 owner")

    subparsers.add_parser("claims", help="输出当前进程的目标占用")
    return parser


def _error(message: str) -> None:
    print(f"funcpatch: {message}", file=sys.stderr)


def _command_manifest(args: argparse.Namespace) -> int:
    try:
        manifest = generate_manifest(args.repo, args.base, args.head, owner=args.owner)
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(manifest.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except (FuncpatchError, OSError) as exc:
        _error(str(exc))
        return 2
    logger.info(
        "命令行生成清单成功 owner=%s 单元=%d 盲区=%d 输出=%s",
        manifest.owner,
        len(manifest.units),
        len(manifest.uncertainties),
        out_path,
    )
    print(
        f"已生成清单 owner={manifest.owner}，单元 {len(manifest.units)} 个，"
        f"盲区 {len(manifest.uncertainties)} 处"
    )
    for unit in manifest.units:
        print(f"  {unit.target} [{unit.kind}]")
    return 0


def _command_check(args: argparse.Namespace) -> int:
    try:
        data = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
        manifest = PatchManifest.from_dict(data)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValidationError) as exc:
        _error(f"清单读取失败：{exc}")
        return 1
    result = validate_manifest(manifest, owner=args.owner)
    if not result.ok:
        logger.warning("命令行校验未通过 owner=%s 问题=%s", args.owner, result.problems)
        for problem in result.problems:
            _error(problem)
        return 1
    registry = Registry(manifest, selected_owner=args.owner, strict=True)
    try:
        registry.apply()
    except FuncpatchError as exc:
        _error(str(exc))
        return 1
    registry.revert_all()
    print("清单可应用")
    return 0


def _command_claims() -> int:
    print(json.dumps(claims_snapshot(), ensure_ascii=False, indent=2, sort_keys=True))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.verbose:
        logging.basicConfig(level=logging.DEBUG, format="%(levelname)s %(name)s: %(message)s")
    if args.command == "manifest":
        return _command_manifest(args)
    if args.command == "check":
        return _command_check(args)
    if args.command == "claims":
        return _command_claims()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
