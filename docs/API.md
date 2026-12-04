# API 参考

所有名称从 `funcpatch` 顶层导出。

## 清单与生成

- `generate_manifest(repo, base, head, *, owner="") -> PatchManifest`
  从 git commit 范围生成补丁清单。只读 git blob，不 import 目标代码。
- `PatchManifest`：一等交付物，可序列化为 JSON/TOML。
  字段：`schema_version` / `base_commit` / `head_commit` / `owner` /
  `units` / `externals` / `renames` / `uncertainties` / `metadata`。
- `SymbolUnit`：需要 by-value 部署的符号单元。
  字段：`symbol_id` / `kind` / `name` / `qualname` / `module` / `locator` /
  `aliases` / `discriminator` / `payload` / `decoration` / `deps` /
  `expect_base_hash` / `replacement_hash`。
- `TargetLocator`：结构化目标定位（module / path / descriptor_kind /
  discriminator / expect_hash）。
- `ExternalRef`：by-reference 外部依赖，带 hash 断言与失配策略。
- `SymbolRename`：符号级旧名 → symbol_id 映射。
- `Uncertainty`：静态分析盲区（getattr/eval/exec/import_star/dynamic_import/unresolved）。
- `make_symbol_id(module, qualname, span, blob) -> str`：稳定符号身份。

## 手动插件

- `patch(target, *, owner="", expect_hash="")`：把函数声明为目标的替代实现。
  `target` 为 `"module:attr"`；`expect_hash` 省略时从目标模块当前实现读取。
- `manifest_from_functions(module=None, *, owner="") -> PatchManifest`：收集调用方模块中
  所有 `@patch` 声明，生成清单。
- `SymbolUnit.from_function(target_module, target_attr, func, *, expect_hash="")`：从函数
  对象构造单个单元（函数必须有可读取的真实源码）。

替换函数在运行时可以直接引用 `__funcpatch_original__`（指向被替换前的真实对象），
funcpatch 在每个单元独立的命名空间里注入它，多个补丁并存时互不干扰。无需包装原函数。

## 依赖分析

- `analyze_dependencies(source) -> (edges, uncertainties)`
  用 LibCST 静态分析模块源码，返回 `{符号名: 直接依赖}` 与不确定性清单。
- `transitive_closure(edges, roots) -> tuple[str, ...]`
  传递闭包到不动点，自边/互边靠 seen 终止。

## 运行时

- `Registry(manifest, *, strict=False)`：补丁注册表
- `Registry.validate() -> list[str]`：清单预校验
- `Registry.apply() -> bool`：两阶段应用
- `Registry.revert_all() -> int`：回滚全部
- `Registry.transaction()`：上下文管理器，异常时回滚块内新增补丁
- `Registry.is_applied(symbol_id) -> bool`
- `claim_key` / `claims_snapshot` / `clear_claim`：进程级占用表。
  property 的 get/set/delete 视为不同占用键。

## 配置

- `load_config(path=None) -> SelectionConfig`
- `SelectionConfig(default_owner, enabled)`：清单级 owner 选择配置。
- `parse_enabled`：解析 FUNC_PATCH_ENABLED。
owner 由 toml `[funcpatch.default]` 或环境变量 `FUNC_PATCH_OWNER` 决定，整体选中或跳过一个清单。

## 校验与审计

- `validate_manifest(manifest) -> ValidationResult`
- `validate_all(manifests) -> list[ValidationResult]`
- `AuditReport`：entries / conflicts / rejections，`log()` 增量打印，`to_dict()` 导出。

## 生命周期

- `bootstrap(manifests=None, config=None) -> Registry`：幂等初始化 + post-import hook。
- `shutdown() -> int`：回滚并清空全局状态。
- `get_registry()` / `get_report()`

## git 工具

- `changed_files(repo, base, head) -> tuple[ChangedFile, ...]`
- `read_blob(repo, rev, path) -> str | None`
- `module_name(file) -> str`

## 异常

`FunCPatchError` 基类；`PatchRejectedError` / `PathResolutionError` /
`TargetNotFoundError` / `ConflictError` / `ValidationError` / `GenerationError`；
警告 `FunCPatchWarning` / `DeprecatedTargetWarning`。
