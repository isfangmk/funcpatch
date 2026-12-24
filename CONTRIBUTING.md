# 贡献指南

感谢愿意为 funcpatch 提交问题、文档或代码改进。参与贡献前，请先阅读 [README.md](README.md)、
[ARCHITECTURE.md](ARCHITECTURE.md) 与 [docs/API.md](docs/API.md)，理解清单模型与运行时约束。

## 开发环境

需要 Python 3.10 及以上版本。建议在独立虚拟环境中安装开发依赖：

```bash
python -m venv .venv
source .venv/bin/activate        # Windows PowerShell 使用 .\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

## 本地检查

提交前请确保以下命令全部通过：

```bash
ruff check .
ruff format --check .
basedpyright
pytest -q --cov=funcpatch --cov-report=term-missing
```

示例位于 `examples/`，可单独运行验证端到端行为：

```bash
python -m examples.showroom.run
python -m examples.gitflow.run
```

独立补丁包示例需要先安装本地插件包：

```bash
python -m pip install --no-deps -e examples/distributed/plugin
FUNC_PATCH_OWNER=acme python -m examples.distributed.run
FUNC_PATCH_OWNER=globex python -m examples.distributed.run
python -m examples.distributed.run
```

## 测试要求

- 新增行为需要覆盖成功路径、失败路径与回滚路径。
- 涉及目标写入的测试必须验证失败后目标保持原实现、占用全部释放。
- 依赖 git 的测试应自行创建临时仓库，不依赖本机仓库状态。
- 不要在测试中修改现有测试契约来规避真实问题。

## 设计约束

- 清单是唯一交付物：生成、校验与应用逻辑不要绕过 `PatchManifest`。
- 应用必须保持两阶段语义：先校验与合成，再写入目标；失败不留半成品。
- 同一目标在进程内只能归一个清单占用；property 的 getter/setter/deleter 分别占用。
- 注释使用中文，只说明做什么与为什么；关键路径记录必要的日志。
- 新增公开 API 时同步更新 `docs/API.md`、`docs/USAGE.md` 与 `CHANGELOG.md`。

## 提交规范

- 提交信息只描述改动本身，不添加工具或协作者署名。
- 一个提交聚焦一个主题，避免把无关重构与行为变更混在一起。
- 提交 Pull Request 前请确认工作区没有测试临时文件、缓存或本地 IDE 配置。
