# funcpatch

[![PyPI](https://img.shields.io/pypi/v/funcpatch.svg?maxAge=3600)](https://pypi.org/project/funcpatch/)
[![Python](https://img.shields.io/pypi/pyversions/funcpatch.svg)](https://pypi.org/project/funcpatch/)
[![License](https://img.shields.io/badge/license-BSD--3--Clause-blue.svg)](LICENSE)

**在不修改任何源码的前提下，用插件完整替换函数实现。一份补丁清单一个 owner，同一目标一次只由一个 owner 生效。**

funcpatch 面向这样的场景：同一套核心代码交付给多个客户，每个客户都要改某些函数的内部逻辑。你不想改主分支、不想为每个客户 fork，也不想让多个客户的补丁互相污染。funcpatch 让每个客户作为独立补丁清单存在，部署时明确选中哪个 owner 的清单生效。

## 架构（清单驱动）

核心是 **PatchManifest（补丁清单）**。清单有两种来源：

```
来源一（从 git 生成）：
git commit 范围 (base..head)
  → 静态分析（LibCST 依赖闭包，不执行目标代码）
  → PatchManifest

来源二（手动声明）：
@patch("module:attr", owner="client_a") 的函数
  → manifest_from_functions()
  → PatchManifest

统一后续流程：
  PatchManifest
      ├─ SymbolUnit[]      需要部署的符号单元（稳定 symbol_id 身份）
      ├─ ExternalRef[]     by-reference 外部依赖（带 hash 断言）
      ├─ SymbolRename[]    符号级旧名→新身份
      └─ Uncertainty[]     静态盲区（禁止静默丢弃）
  → 两阶段 apply
      ├─ phase1 校验基线 hash + 在目标命名空间合成实现
      └─ phase2 依赖绑定（递归/互调/旧名自然解析）
  → 审计 + 可回滚状态机
```

关键设计：

- **稳定 symbol_id**（模块 + 原始 qualname + 定义 span + blob sha）作身份锚点，与当前名字解耦——解决重命名、递归、同名定义。
- **依赖闭包静态过近似**（LibCST 传递闭包到不动点）——漏依赖会破坏函数，多带依赖通常无害；`getattr`/`eval` 等静态盲区显式标 Uncertainty。
- **目标命名空间 exec**——replacement 在目标模块的 globals 里合成，依赖（helper、常量、装饰器）从主干解析，不需要打包复制。
- **单一生效不变式**——进程级占用表，一个目标（property 各 part 独立）最多一个 owner。

## 快速开始

定义补丁清单（从 git 自动生成）：

```bash
funcpatch manifest --repo /path/to/repo --base <基线commit> \
  --head <定研HEAD> --owner client_a --out patches/manifest.json
```

校验、部署：

```bash
funcpatch validate --manifest patches/manifest.json
funcpatch apply --manifest patches/manifest.json
```

owner 由 `funcpatch.toml` 或环境变量选择（清单级：一个清单整体选中或跳过）：

```bash
export FUNC_PATCH_OWNER=client_a
```

```toml
[funcpatch.default]
owner = "client_a"
```

全局关闭：`export FUNC_PATCH_ENABLED=false`。

## CLI

```bash
funcpatch manifest    # 从 commit 范围生成补丁清单
funcpatch validate    # 校验清单（只读，两阶段提交的检查阶段）
funcpatch apply       # 应用清单
funcpatch claims      # 查看进程目标占用
```

## Python API

```python
from pathlib import Path
import funcpatch

manifest = funcpatch.generate_manifest(Path("repo"), "HEAD~200", "HEAD", owner="client_a")
result = funcpatch.validate_manifest(manifest)
registry = funcpatch.Registry(manifest)
registry.apply()
registry.revert_all()
```

核心类型：`PatchManifest`、`SymbolUnit`、`TargetLocator`、`ExternalRef`、`SymbolRename`、`Uncertainty`。

## 文档

- [docs/API.md](docs/API.md)：API 参考
- [ARCHITECTURE.md](ARCHITECTURE.md)：架构决策与研究依据
- [docs/VERIFICATION.md](docs/VERIFICATION.md)：真实项目验证记录

## 许可证

BSD-3-Clause
