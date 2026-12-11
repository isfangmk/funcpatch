# funcpatch 示例

每个目录都能独立运行。从仓库根目录执行：

| 目录 | 内容 | 运行方式 |
|---|---|---|
| [basic/](basic/) | 最小示例：一条补丁，应用 → 效果 → 回滚 | `python -m examples.basic.run` |
| [types/](types/) | async / classmethod / staticmethod / property 的替换 | `python -m examples.types.run` |
| [dependencies/](dependencies/) | 引用归属：助手随单元部署，目标模块符号按引用校验 | `python -m examples.dependencies.run` |
| [from_git/](from_git/) | 从 commit 范围生成清单并应用 | `python -m examples.from_git.run` |
| [packages/](packages/) | 作为独立 pip 包分发，entry point 发现 | 见 [packages/README.md](packages/README.md) |

## 命名约定

| 文件名 | 职责 |
|---|---|
| `demo_module.py` | 主分支代码（被补丁的目标），示例中不修改它 |
| `patch.py` | 补丁定义：`@patch` 声明与替代实现 |
| `run.py` | 运行入口：应用 → 观察 → 回滚，并断言结果 |

## 示例之间没有依赖

每个示例的目标模块与补丁模块都定义在自己的包内；`from_git` 在临时目录里
自建 git 仓库，`packages` 依赖 `examples.basic.demo_module` 作为被替换的主分支模块。

运行前先安装 funcpatch（仓库内开发安装）：

```bash
pip install -e ".[dev]"
```
