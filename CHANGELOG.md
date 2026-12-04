# Changelog

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)。

## [1.0.0] - 2026-12-04

清单驱动架构（PatchManifest）。

### 新增

- **PatchManifest 数据模型**：稳定的 symbol_id 身份锚点、结构化 TargetLocator、
  by-value/by-reference 二分、符号级 rename 映射、Uncertainty 显式记录静态盲区。
- **LibCST 依赖闭包**：静态传递闭包到不动点，解决间接依赖链 A→B→C；
  `getattr`/`eval` 等动态引用显式标 Uncertainty，不静默丢弃。
- **目标命名空间 exec**：replacement 在目标模块 globals 里合成，
  依赖（helper、常量、装饰器）从主干解析，不再打包复制。
- **两阶段 apply**：先校验基线 hash、再合成安装；递归/互调/旧名自然解析。
- **完整能力重建**：三层 owner 选择、审计、两阶段校验、post-import hook、
  双发现、事务回滚、进程级占用表。

### 设计依据

见 ARCHITECTURE.md。调研了 wrapt/gorilla/pluggy/LibCST/rope/cloudpickle/dill/
git patch/Java agent 等成熟项目的设计范式。


