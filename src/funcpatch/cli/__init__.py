"""funcpatch 命令行工具：补丁清单生成与部署诊断。

子命令：
  manifest  从 commit 范围生成补丁清单
  validate  校验补丁清单能否应用（只读）
  apply     应用补丁清单（默认进程内）
  claims    查看进程级目标占用
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from pathlib import Path

from funcpatch._claims import claims_snapshot
from funcpatch._generator import generate_manifest
from funcpatch._manifest import PatchManifest
from funcpatch._registry import Registry
from funcpatch.validation import validate_manifest


def _cmd_manifest(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    manifest = generate_manifest(repo, args.base, args.head, owner=args.owner)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps(manifest.to_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"范围 {args.base}..{args.head}")
    print(f"生成单元 {len(manifest.units)} 个，不确定性 {len(manifest.uncertainties)} 项")
    for unit in manifest.units:
        print(f"  {unit.locator.target}  deps={len(unit.deps)}")
    print(f"已写入：{out}")
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    manifest = _load_manifest(Path(args.manifest))
    result = validate_manifest(manifest, owner=args.owner)
    if not result.ok:
        for p in result.problems:
            print(f"  {p}")
        return 1
    print("清单校验通过")
    return 0


def _load_manifest(path: Path) -> PatchManifest:
    """从 JSON 完整还原清单（与 to_dict 往返一致）。"""
    return PatchManifest.from_dict(json.loads(path.read_text(encoding="utf-8")))


def _cmd_apply(args: argparse.Namespace) -> int:
    manifest = _load_manifest(Path(args.manifest))
    reg = Registry(manifest)
    return 0 if reg.apply() else 1


def _cmd_claims(_args: argparse.Namespace) -> int:
    print(json.dumps(claims_snapshot(), ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="funcpatch", description="funcpatch 补丁清单工具")
    sub = parser.add_subparsers(dest="command", required=True)

    m = sub.add_parser("manifest", help="从 commit 范围生成补丁清单")
    m.add_argument("--repo", required=True, metavar="DIR")
    m.add_argument("--base", required=True, metavar="COMMIT")
    m.add_argument("--head", required=True, metavar="COMMIT")
    m.add_argument("--owner", required=True)
    m.add_argument("--out", required=True, metavar="FILE")
    m.set_defaults(func=_cmd_manifest)

    v = sub.add_parser("validate", help="校验补丁清单（只读）")
    v.add_argument("--manifest", required=True, metavar="FILE")
    v.add_argument("--owner", default="", help="当前部署选中的 owner，校验清单归属是否匹配")
    v.set_defaults(func=_cmd_validate)

    a = sub.add_parser("apply", help="应用补丁清单")
    a.add_argument("--manifest", required=True, metavar="FILE")
    a.set_defaults(func=_cmd_apply)

    c = sub.add_parser("claims", help="查看进程目标占用")
    c.set_defaults(func=_cmd_claims)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)
