# 使用指南

## 安装

```bash
pip install funcpatch
```

开发安装：`pip install -e ".[dev]"`（见根目录 `pyproject.toml`）。

依赖：`wrapt >= 2.5`（后导入钩子与属性替换）、`libcst >= 1.0`（依赖闭包分析）。

## 场景

一套核心代码交付给多个客户，每个客户要改某些函数的内部逻辑。
不改主分支、不 fork、不让多个客户的补丁互相污染。
每个客户作为独立补丁清单存在，部署时指定哪个 owner 生效。


## 不依赖 commit：直接写插件

只想写一个替代函数、不想从 git 范围生成时，用 `patch` 装饰器：

```python
from funcpatch import patch, manifest_from_functions


@patch("app.core:compute", owner="client_a")
def my_compute(x):
    return x * 2


manifest = manifest_from_functions()  # 收集本模块所有 @patch 声明
```

替代实现必须是写在真实 .py 文件里的函数（`inspect` 能取源码）。
`expect_hash` 省略时从目标模块的当前实现读取；主干已部署的版本必须与之一致。
`@patch` 装饰会在生成清单时剥掉，不会进入替代实现。

替代函数可以直接调用 `__funcpatch_original__` 来复用主分支原实现：

```python
@patch("app.core:compute", owner="client_a")
def my_compute(x):
    return __funcpatch_original__(x) + 2
```

`__funcpatch_original__` 由 funcpatch 在每个单元独立的命名空间里注入，指向被替换前
的真实对象。多个补丁并存时互不干扰。由于替换函数的依赖仍从目标模块解析，写法与
普通函数一致；不需要包装（wrap）原函数。

也可以用 `SymbolUnit.from_function(module, attr, func)` 手动构造单个单元。

## 三步流程

### 1. 生成清单

从 git 的 commit 范围生成补丁清单：

```bash
funcpatch manifest --repo /path/to/repo --base <基线commit>   --head <定研HEAD> --owner client_a --out manifest.json
```

取 `(base, head]` 的净差异，每个改动函数生成一条 `SymbolUnit`：
- 稳定 `symbol_id`（模块 + 原始 qualname + 定义 span + blob sha）
- 无损源码副本（LibCST 提取，保留装饰器/注释/格式）
- 依赖闭包与 hash 断言

可用 Python API：

```python
from pathlib import Path
import funcpatch

manifest = funcpatch.generate_manifest(Path("repo"), "HEAD~300", "HEAD", owner="client_a")
```

### 2. 部署前校验（只读）

```bash
funcpatch validate --manifest manifest.json
```

```python
from funcpatch import validate_manifest

result = validate_manifest(manifest)
assert result.ok, result.problems
```

校验项：owner 一致性、payload/基线 hash 完整、目标定位、
Uncertainty 拒绝策略、外部依赖可解析。

### 3. 应用与回滚

```python
from funcpatch import Registry

reg = Registry(manifest)
assert reg.apply() is True
reg.revert_all()
```

`apply()` 分两阶段：先校验基线 hash 并在目标命名空间合成实现（exec），
再校验依赖绑定与外部 hash。任一失败都回滚已应用单元。

事务上下文（块内异常时只回滚块内新增补丁）：

```python
with reg.transaction():
    reg.apply()
```

## owner 选择

owner 是清单级的（一份清单整体选中或跳过）。来源与优先级：

```toml
[funcpatch.default]
owner = "client_a"
```

环境变量 `FUNC_PATCH_OWNER` 可覆盖；两者都未设置则 fail-safe 不应用。

或环境变量 `FUNC_PATCH_OWNER=client_a`。未命中时不应用（fail-safe）。

全局关闭：`FUNC_PATCH_ENABLED=false`。

## 延迟加载

```python
import funcpatch
from funcpatch import bootstrap

manifest = funcpatch.generate_manifest(repo, base, head)
bootstrap([manifest])
# 之后 import 目标模块时补丁自动生效
```

`shutdown()` 回滚全部并清空全局状态。

## 诊断

```bash
funcpatch claims
```

Python API：`claims_snapshot()` / `clear_claim(target)`；
审计通过 `AuditReport`（entries / conflicts / rejections）。

## CLI 一览

```bash
funcpatch manifest    # 从 commit 范围生成清单
funcpatch validate    # 校验清单（只读）
funcpatch apply       # 应用清单
funcpatch claims      # 查看目标占用
```

## 已知边界

- `getattr`/`eval`/`exec` 等动态引用无法静态判定，标记 `Uncertainty`，
  按策略处理（默认保守包含），不静默丢弃。
- 跨顶层包、非标准 `lib/` 布局的外部依赖可能漏 ExternalRef。
- 生成阶段不 import 目标代码；运行阶段的 apply 会 import 目标模块。
