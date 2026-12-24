# API 参考

所有名称从 `funcpatch` 顶层导出。

## 声明与清单

- `patch(target, *, owner, kind=None)`：把函数声明为目标的替代实现。
  `target` 为 `"module:attr"`，模块段与属性段都是合法 Python 标识符点分路径；
  `owner` 必填。`kind` 省略时以目标实际的种类为准；property 可显式指定
  `property_get` / `property_set` / `property_delete`，另支持 `classmethod` / `staticmethod`。
- `manifest_from_functions(module=None, *, owner="") -> PatchManifest`：收集模块里的
  `@patch` 声明。`module` 省略时取调用方模块；`owner` 省略时要求所有声明属于同一个 owner。
- `generate_manifest(repo, base, head, *, owner) -> PatchManifest`：从 git commit 范围
  生成清单。只读 git blob，不执行目标代码；解析子模块链与命名空间包前缀，依赖未解析
  项目符号的单元会被跳过并记录 `unsupported`。
- `module_name(file) -> str`：仓库内文件路径 → 点分模块名；不是可导入源码时返回空串。

### 清单结构

- `PatchManifest`：`owner` / `units` / `uncertainties` / `base_commit` / `head_commit` /
  `schema_version`。`to_dict()` / `from_dict()` 与 JSON 往返；`merged_with(other)` 合并
  同 owner 的清单（同一目标同一 `kind` 重复则抛 `ValidationError`）；
  `unit_for(target, *, kind=None)`。
- `PatchUnit`：`target` / `kind` / `payload`（替代实现源码）/ `base_fingerprint` /
  `references`。属性 `module` / `path` / `top_level`。
- `Reference`：`target` / `kind` / `mode` / `name` / `base_fingerprint`。
  `mode` 为 `REPLACE`（引用本清单的另一个单元，目标必须存在于清单内）或 `VERIFY`
  （引用目标环境的符号；`base_fingerprint` 非空时校验源码指纹）。项目内符号记录基线
  指纹，标准库与第三方符号不记录源码指纹。`name` 是替代实现里绑定的名字，经属性访问时为空。
- `Uncertainty`：`kind`（`getattr` / `eval` / `exec` / `dynamic_import` / `import_star` /
  `unresolved` / `value_changed` / `unsupported` / `class_changed` /
  `definition_added` / `definition_removed`）/ `site` / `policy`
  （`note` 记录；`reject` 时清单校验不通过）。

## 运行时

- `Registry(manifest, *, selected_owner="", strict=False)`：一份清单的运行期状态，
  实例方法由实例锁保护。
  - `check() -> list[str]`：静态校验清单自身，不导入目标模块。
  - `apply(modules=None) -> bool`：先静态校验清单，再两阶段应用；按目标模块的
    `__future__` 标志编译替代实现。`modules` 给定时只应用这些模块里的单元。
    任一单元失败会回滚本批已写入目标与导入别名并释放占用；`strict` 抛异常，否则返回 `False`。
    失败结果不缓存，修复基线、依赖或占用状态后可再次调用 `apply()`。
  - `revert_all() -> int`：回滚本注册表的全部补丁并释放占用。
  - `is_applied(target, kind=None)` / `applied_targets`。
- `claim_key(target, kind) -> str`：占用键。property 的 get/set/delete 是三个独立目标。
- `claims_snapshot() -> dict[str, str]`：当前进程的目标占用（占用键 → owner）。
- `clear_claim(target, kind="function") -> bool`：强制释放一个占用。

## 部署

- `Selection(owner="", enabled=True)`：`selects(manifest_owner)` 判定清单是否被选中。
- `load_selection(path=None) -> Selection`：读取 `funcpatch.toml` 与环境变量
  （Python 3.10 通过 `tomli` 解析）。
- `parse_enabled(value) -> bool`：解析 `FUNC_PATCH_ENABLED`；只接受明确的开关值，
  未知值记录警告并返回 `False`。
- `bootstrap(manifests=None, selection=None) -> Registry`：选清单并注册导入后钩子，幂等。
  `manifests` 省略时自动发现。
- `discover_manifests() -> list[PatchManifest]`：从 entry point 组 `funcpatch.manifests`
  与包 `funcpatch.manifests` 发现清单。
- `shutdown() -> int`：回滚全部并清空全局状态。
- `get_registry() -> Registry | None`。

## 校验与分析

- `validate_manifest(manifest, *, owner="") -> ValidationResult`：只读静态校验，
  覆盖 owner、`target` 格式、替换种类、重复目标及同目标种类一致性（property 各部分
  可与彼此共存，但不能与非 property 种类混用）、替代实现语法（不继承调用方
  future 编译标志）、基线指纹、引用模式与 replace 目标归属、盲区策略。
  `ValidationResult.ok` / `.problems` / `.to_dict()`。
- `analyze(source, package="") -> Analysis`：静态分析模块源码，覆盖函数、类、异步函数、
  推导式、lambda、`match` 模式与 `try/except*`。
  `Analysis.free`（路径 → 作用域外的自由名）、`.imports`（绑定名 → 来源）、
  `.chains`（路径 → 属性链）、`.uncertainties`。
- `fingerprint(source) -> str`：归一化源码指纹（去 docstring、去缩进、重新排版后取
  sha256 前 16 位）。

## 异常

`FuncpatchError` 基类；`PatchRejectedError`（清单校验失败、基线漂移、依赖漂移、
owner 未命中、合成或写入失败）、`TargetNotFoundError`、`ConflictError`（目标已被其它
清单占用）、`ValidationError`、`GenerationError`。
