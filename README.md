# funcpatch

[![PyPI](https://img.shields.io/pypi/v/funcpatch.svg?style=flat&maxAge=3600)](https://pypi.org/project/funcpatch/)
[![Python](https://img.shields.io/pypi/pyversions/funcpatch.svg?style=flat&maxAge=3600)](https://pypi.org/project/funcpatch/)
[![CI](https://github.com/isfangmk/funcpatch/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/isfangmk/funcpatch/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-BSD--3--Clause-blue.svg)](LICENSE)

**在不修改任何源码的前提下，用补丁清单完整替换函数实现。一份清单一个 owner，同一目标一次只由一个 owner 生效。**

funcpatch 面向这样的场景：同一套核心代码交付给多个客户，每个客户都要改某些函数的内部逻辑。你不想改主分支、不想为每个客户 fork，也不想让多个客户的补丁互相污染。每个客户作为独立补丁清单存在，部署时明确选中哪个 owner 的清单生效。

## 安装

```bash
pip install funcpatch
```

依赖：`wrapt >= 2.5`（导入后钩子）、`libcst >= 1.0`（无损提取定义源码）、
`tomli >= 2.0`（仅 Python 3.10，解析 `funcpatch.toml`）。

## 快速开始

写一个替代实现，用 `@patch` 声明它替换谁、归谁所有：

```python
# patches_client_a.py
from funcpatch import manifest_from_functions, patch


@patch("app.core:compute", owner="client_a")
def compute(x):
    return x * 2


manifest = manifest_from_functions()
```

部署时选中 owner，导入目标模块即生效：

```python
import funcpatch

funcpatch.bootstrap([patches_client_a.manifest])  # 读 FUNC_PATCH_OWNER / funcpatch.toml
import app.core  # compute 已是 client_a 的实现
```

也可以不写插件，直接从 git 的 commit 范围生成清单：

```bash
funcpatch manifest --repo /path/to/repo --base <基线commit> --head <定制HEAD> \
  --owner client_a --out manifest.json
funcpatch check --manifest manifest.json --owner client_a
funcpatch claims
```

## 清单

清单是可序列化、可审计的交付物（JSON）：

| 字段 | 含义 |
|---|---|
| `owner` | 清单归属；部署时整体选中或跳过 |
| `units[]` | 替换单元：目标、种类、替代实现源码、基线指纹、引用 |
| `units[].references[]` | 替代实现引用的符号：`replace` 指向本清单的另一个单元，`verify` 指向目标环境的符号（项目内符号带基线指纹，标准库/第三方只解析绑定） |
| `uncertainties[]` | 静态分析盲区（`getattr` / `eval` / `exec` / `import *` / `unresolved` / `value_changed` / `unsupported` 等），记录而不丢弃 |

## 保证

- **基线校验**：目标实现与清单记录的基线指纹不一致时拒绝应用，走原实现。
- **单一生效**：一个目标（含 property 的 get/set/delete）在进程内只归一份清单所有，冲突时拒绝。
- **失败原子**：全部单元校验、合成通过后才写入目标；任一失败不留半成品。
- **失败安全**：未配置 owner、清单无 owner、owner 未命中时不应用任何补丁。
- **可回滚**：`Registry.revert_all()` / `shutdown()` 还原目标与被重绑定的导入别名。

## 示例

每个目录都能独立运行（`python -m examples.<name>.run`），完整说明见
[examples/README.md](examples/README.md)：

| 目录 | 内容 |
|---|---|
| [showroom](examples/showroom/) | 声明式补丁：两个 owner 切换、成员类型、本地助手、冲突拦截与回滚 |
| [gitflow](examples/gitflow/) | 经 CLI 从 git 提交范围生成清单、盲区审计、只读校验与回滚 |
| [distributed](examples/distributed/) | 独立 pip 发行包通过 entry point 提供多个 owner 清单，自动发现与失败安全 |

## 文档

- [docs/USAGE.md](docs/USAGE.md)：使用指南
- [docs/API.md](docs/API.md)：API 参考
- [examples/README.md](examples/README.md)：可运行示例
- [ARCHITECTURE.md](ARCHITECTURE.md)：架构决策与依据
- [CONTRIBUTING.md](CONTRIBUTING.md)：开发与贡献指南

## 许可证

BSD-3-Clause
