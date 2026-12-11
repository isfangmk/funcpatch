"""在真实部署形态下启动 HivisionIDPhotos 的 FastAPI 服务。

被测仓库必须已经在 sys.path 上（由调用方通过 PYTHONPATH 指定）。

    python scripts/hivision_serve.py --port 8765
    python scripts/hivision_serve.py --port 8765 --manifest manifest.json

给了清单就先 bootstrap：目标模块首次导入时补丁自动生效，模拟 .pth 引导；
没给清单则原样启动，作为基线对照组。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import uvicorn


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hivision-serve")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--manifest", metavar="FILE", default="")
    args = parser.parse_args(argv)

    if args.manifest:
        from funcpatch import PatchManifest, Selection, bootstrap, get_registry

        manifest = PatchManifest.from_dict(
            json.loads(Path(args.manifest).read_text(encoding="utf-8"))
        )
        bootstrap([manifest], Selection(owner=manifest.owner))
        print(f"[serve] 已 bootstrap owner={manifest.owner} 单元={len(manifest.units)}", flush=True)

    import deploy_api

    if args.manifest:
        registry = get_registry()
        applied = registry.applied_targets if registry is not None else ()
        print(f"[serve] 导入后已生效：{list(applied)}", flush=True)

    uvicorn.run(deploy_api.app, host="127.0.0.1", port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
