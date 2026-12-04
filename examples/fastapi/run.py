"""示例入口：通过 funcpatch 引导并运行 FastAPI 服务。

用法：
    pip install "funcpatch[web]"   # 或额外安装 fastapi + uvicorn
    python -m examples.fastapi.run

启动后访问 GET http://127.0.0.1:8000/headers 查看生效的请求头。
"""

from __future__ import annotations

from funcpatch import SelectionConfig, bootstrap, get_registry

from . import patch as patch_module


def main() -> None:
    config = SelectionConfig(default_owner="client_a", enabled=True)
    bootstrap([patch_module.manifest()], config=config)

    # 在引导之后导入服务：hook 会拦截首次导入并应用补丁。
    from .demo_module import app

    registry = get_registry()
    units = registry.manifest.units if registry else ()
    print(f"owner=client_a, patch units={len(units)}")
    print("启动后访问 GET http://127.0.0.1:8000/headers 查看生效的请求头")

    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8000)


if __name__ == "__main__":
    main()
