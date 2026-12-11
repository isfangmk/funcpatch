"""funcpatch 命令行工具。

manifest  从 commit 范围生成补丁清单
check     校验清单能否应用（只读，不改动任何目标）
claims    查看进程目标占用
"""

from __future__ import annotations

import argparse
import json
import logging
from collections.abc import Sequence
from pathlib import Path

from .exceptions import FuncpatchError
from .generator import generate_manifest
from .manifest import PatchManifest
from .registry import Registry, claims_snapshot


def _load(path: str) -> PatchManifest:
    return PatchManifest.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))


def _cmd_manifest(args: argparse.Namespace) -> int:
    manifest = generate_manifest(Path(args.repo).resolve(), args.base, args.head, owner=args.owner)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(manifest.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"范围 {args.base}..{args.head}  owner={args.owner}")
    print(f"单元 {len(manifest.units)} 个，盲区 {len(manifest.uncertainties)} 处")
    for unit in manifest.units:
        print(f"  {unit.target}  ({unit.kind})  引用 {len(unit.references)} 个")
    for uncertainty in manifest.uncertainties:
        print(f"  ! {uncertainty.kind} @ {uncertainty.site}")
    print(f"已写入 {out}")
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    manifest = _load(args.manifest)
    registry = Registry(manifest, selected_owner=args.owner, strict=True)
    try:
        registry.apply()
    except FuncpatchError as exc:
        print(f"清单不可应用：{exc}")
        return 1
    finally:
        registry.revert_all()
    print(f"清单可应用：{len(manifest.units)} 个单元，owner={manifest.owner}")
    return 0


def _cmd_claims(_args: argparse.Namespace) -> int:
    print(json.dumps(claims_snapshot(), ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="funcpatch", description="funcpatch 补丁清单工具")
    parser.add_argument("-v", "--verbose", action="store_true", help="输出详细日志")
    sub = parser.add_subparsers(dest="command", required=True)

    m = sub.add_parser("manifest", help="从 commit 范围生成补丁清单")
    m.add_argument("--repo", required=True, metavar="DIR")
    m.add_argument("--base", required=True, metavar="COMMIT")
    m.add_argument("--head", required=True, metavar="COMMIT")
    m.add_argument("--owner", required=True)
    m.add_argument("--out", required=True, metavar="FILE")
    m.set_defaults(func=_cmd_manifest)

    c = sub.add_parser("check", help="校验清单能否应用（只读）")
    c.add_argument("--manifest", required=True, metavar="FILE")
    c.add_argument("--owner", default="", help="部署选中的 owner；与清单不符则拒绝")
    c.set_defaults(func=_cmd_check)

    s = sub.add_parser("claims", help="查看进程目标占用")
    s.set_defaults(func=_cmd_claims)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.verbose:
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    try:
        return int(args.func(args))
    except FuncpatchError as exc:
        print(f"funcpatch: {exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
