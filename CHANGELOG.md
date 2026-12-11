# Changelog

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)。

## [2.1.0] - 2026-12-11

首个版本。

### 新增

- **清单模型**：`PatchManifest` / `PatchUnit` / `Reference` / `Uncertainty`，
  可序列化为 JSON。替代实现引用的每个符号都声明归属：随清单替换（`replace`）、
  按引用校验（`verify`）或随单元部署。
- **声明式插件**：`@patch(target, owner=)` + `manifest_from_functions()`。
  插件模块里的助手函数随单元部署，导入的名字在部署时绑定到目标环境。
- **git 生成**：`generate_manifest(repo, base, head, owner=)` 只读 git blob，
  不执行目标代码。
- **语义指纹**：按 AST 归一化后取哈希，docstring、注释、缩进、格式变化不触发误拒。
- **两阶段应用**：全部校验、绑定、合成通过后才写入目标；失败不留半成品，占用全部释放。
- **单一生效**：进程级占用表，property 各部分独立；冲突拒绝。
- **部署选择**：`funcpatch.toml` 与环境变量选 owner；未配置、未命中时 fail-safe。
- **引导层**：`bootstrap()` / `shutdown()` / 清单发现（entry point 与包）。
- **CLI**：`funcpatch manifest` / `funcpatch check` / `funcpatch claims`。
