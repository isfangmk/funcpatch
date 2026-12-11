# 使用指南

## 安装

```bash
pip install funcpatch
```

依赖：`wrapt >= 2.5`（导入后钩子）、`libcst >= 1.0`（无损提取定义源码）。

## 场景

一套核心代码交付给多个客户，每个客户要改某些函数的内部逻辑。
不改主分支、不 fork、不让多个客户的补丁互相污染。
每个客户作为独立补丁清单存在，部署时指定哪个 owner 生效。

## 方式一：声明式插件

用 `@patch` 声明「替换谁、归谁所有」，替代实现就是普通函数：

```python
# patches_client_a.py
from funcpatch import manifest_from_functions, patch


@patch("app.core:compute", owner="client_a")
def compute(x):
    return x * 2


manifest = manifest_from_functions()
```

- 替代实现必须写在真实 `.py` 文件里（`inspect` 能取到源码）。
- 生成清单时读取目标模块的当前实现作为基线；部署环境必须与之逐语义一致。
- 替代实现可以直接调用 `__funcpatch_original__` 复用原实现。
- 同一模块里的其它定义（助手函数）源码随单元一起部署；导入的名字在部署时绑定到目标环境。

## 方式二：从 git commit 范围生成

```bash
funcpatch manifest --repo /path/to/repo --base <基线commit> --head <定制HEAD> \
  --owner client_a --out manifest.json
```

取 `(base, head]` 的净差异，每个在基线里已存在、且实现发生变化的函数生成一个单元。
全程只读 git blob，不执行目标代码。

## 部署

```python
import funcpatch

funcpatch.bootstrap([patches_client_a.manifest])
```

`bootstrap()` 按部署配置选清单，目标模块导入时自动应用（已导入过则立即应用），
重复调用幂等。`shutdown()` 回滚全部。

也可以不经引导，直接应用：

```python
from funcpatch import Registry

registry = Registry(manifest, selected_owner="client_a")
assert registry.apply() is True
registry.revert_all()
```

`strict=True` 时失败抛领域异常；默认返回 `False`，目标保持原实现。

## owner 选择

owner 是清单级的：选中则整份清单应用，否则整份跳过。

```toml
# funcpatch.toml
[funcpatch]
owner = "client_a"
```

| 环境变量 | 作用 |
|---|---|
| `FUNC_PATCH_OWNER` | 选中的 owner，覆盖 toml |
| `FUNC_PATCH_ENABLED` | `false` / `0` / `off` / `no` 时全局关闭 |
| `FUNC_PATCH_CONFIG` | 配置文件路径，默认 `./funcpatch.toml` |

未配置 owner、清单没有 owner、owner 未命中时都不应用任何补丁。

## 清单发现

不显式传清单时，`bootstrap()` 自动发现：

- entry point 组 `funcpatch.manifests`，指向 `PatchManifest` 或返回它的函数
- 包 `funcpatch.manifests` 下各模块里的 `PatchManifest` 实例

同一 owner 的多份清单会合并；同一目标出现两次时拒绝。

## 校验与诊断

```bash
funcpatch check --manifest manifest.json --owner client_a   # 只读：应用再回滚，不改任何目标
funcpatch claims                                             # 当前进程的目标占用
```

```python
from funcpatch import claims_snapshot, validate_manifest

# 静态校验，不导入目标模块
validate_manifest(manifest, owner="client_a").ok
# {占用键: owner}
claims_snapshot()
```

## 真实项目验证

仓库自带 `scripts/verify_hivision.py`，用开源项目
[HivisionIDPhotos](https://github.com/Zeyi-Lin/HivisionIDPhotos) 做端到端验证：

```bash
git clone --depth 200 https://github.com/Zeyi-Lin/HivisionIDPhotos.git .tmp/HivisionIDPhotos
pip install opencv-python-headless numpy==1.26.4 pillow onnxruntime requests mtcnn-runtime
python scripts/verify_hivision.py .tmp/HivisionIDPhotos
```

脚本把目标仓库切到基线 commit 作为部署环境，从 `(base, head]` 生成清单，
应用 `hivision.utils` 与 `hivision.creator.layout_calculator` 两个模块的 6 个单元，
断言函数签名与返回值确实变成 head 版本，回滚后复原；最后在「源码被本地改过」的
副本上验证基线漂移会被整份拒绝。

## 已知边界

- `getattr` / `eval` / `exec` / `import *` 等动态引用无法静态判定，记入清单的
  `uncertainties`，不静默丢弃。
- 基线里不存在的名字（目标模块也没有）记为 `unresolved` 盲区，单元照常生成，
  运行时若真的引用到会抛 `NameError`。
- 标准库与第三方模块的符号不校验源码，由目标环境提供。
- `importlib.reload` 不会重新触发导入后钩子；需要重新 `apply()`。
