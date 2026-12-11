# 独立补丁包

演示补丁作为独立 pip 包分发、由 funcpatch 通过 entry point 发现。

`client_a` 与 `client_b` 修改同一个目标，归属不同 owner；两个包同时安装时，
由部署配置决定谁生效。

```bash
pip install -e examples/packages/client_a -e examples/packages/client_b

FUNC_PATCH_OWNER=client_a python -m examples.packages.run
FUNC_PATCH_OWNER=client_b python -m examples.packages.run
```

未配置 owner 时两端都不生效——这是失败安全，不是缺陷。

每个包的结构：

```
client_a/
  pyproject.toml                 # [project.entry-points."funcpatch.manifests"]
  client_a_patches/__init__.py   # @patch 声明 + manifest()
```

`manifest()` 返回清单；entry point 指向它。也可以直接指向模块级的
`PatchManifest` 实例。
