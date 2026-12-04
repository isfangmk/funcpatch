# 架构决策记录（ADR）

本文记录 funcpatch 的关键设计决策及其依据。调研基于 wrapt / gorilla / pluggy /
LibCST / rope / cloudpickle / dill / git patch / Java agent 的源码与文档。

使用方式见 [docs/USAGE.md](docs/USAGE.md)，API 见 [docs/API.md](docs/API.md)。

## 决策 1：以 PatchManifest 为一等交付物

补丁清单是可序列化、可审计、可 review 的交付物，包含四个部分：

- `units`：需要部署的符号单元（by-value）
- `externals`：by-reference 外部依赖，带目标环境 hash 断言
- `renames`：符号级旧名 → 稳定身份映射
- `uncertainties`：静态分析盲区，禁止静默丢弃

清单与运行时状态分离：清单描述"要部署什么"，运行时状态（已应用栈、回滚快照、
绑定容器）只存在于进程内。借鉴 quilt 的规范/状态分离与 git-series 的系列版本化。

## 决策 2：稳定 symbol_id 作身份锚点

符号身份由 `(模块路径, 原始 qualname, 定义 span, blob sha)` 计算，与当前名字解耦。

这解决三个同源问题：
- 重命名：旧名通过 `renames` 映射到同一 symbol_id
- 递归/互调：函数体内的旧名通过绑定表解析到同一批 replacement
- 同名不同物：property 三角色、overload、条件定义通过 discriminator 消歧

借鉴 cloudpickle 的 by-value/by-reference 判定（用对象同一性而非名字字符串）。

## 决策 3：静态依赖闭包过近似，动态引用显式化

补丁生成是离线行为，不执行目标 commit 的代码。依赖分析用 LibCST 静态求传递闭包
到不动点（自边/互边靠 seen 终止），保证"全而不漏"。

漏一个依赖（欠近似）会破坏被替换函数；多带一个依赖（过近似）通常无害。
因此闭包必须静态为主。

`getattr`/`eval`/`exec`/`import *` 等静态盲区标记为 `Uncertainty`，
按策略处理（保守包含/要求 trace/拒绝），不静默丢弃。
借鉴 rope 的 `unsure` 显式分类与 pluggy 的 `check_pending`。

借鉴 pytest fixture 闭包的 DFS + 负索引算法处理同名覆盖；不嵌入 rope
（其 `.ropeproject`、全项目扫描、DOA 执行副作用与构建期生成清单冲突）。

## 决策 4：目标命名空间 exec，依赖从主干解析

replacement 在目标模块的 globals 里合成：

```python
exec(compile(unit.payload, ...), vars(target_module))
```

函数体引用的同模块 helper、常量、装饰器天然从目标模块解析，不需要打包复制。
这样补丁只表达"差异"，依赖闭包问题的无解部分（Python 动态特性）被消除。

`phase2_bind` 校验声明的依赖确实在目标命名空间可解析；外部依赖的 hash
与目标环境比对，不一致则拒绝——防止补丁跑在不同版本的 helper 上。

## 决策 5：两阶段 apply + 失败原子性

`apply` 分两阶段：
1. `phase1_install`：逐单元校验基线 hash → 在目标命名空间合成 replacement → 安装
2. `phase2_bind`：校验依赖绑定与外部 hash

任一单元失败都 `revert_all` 回滚已安装单元，不留半成品；strict 模式下
回滚后抛异常。借鉴 pluggy 的两阶段注册（全部校验通过才改状态）。

hash 口径用 `canonical_hash`：去 docstring + 归一化缩进，保证生成期（CST）
与运行期（`inspect.getsource`）一致。docstring 变化不影响函数语义，不触发校验失败。

## 决策 6：单一生效不变式 + 进程级占用表

一个目标（property 各 part 独立）在整个进程内最多一个 owner 生效。
占用表用弱引用记录 Registry，跨 Registry 实例成立，冲突时拒绝并记审计。
借鉴 gorilla 的 `allow_hit=False`（拒绝覆盖）与 pluggy 的 `set_blocked`。

不做多层堆叠：堆叠会掩盖误部署（两个客户的包同时装上）。

## 决策 7：owner 清单级选择，部署层决策

owner 由配置决定（toml `[funcpatch.default]` 或环境变量 `FUNC_PATCH_OWNER`），
不写死在补丁里。owner 是清单级的：一份清单整体选中或跳过，不做按目标的分别选择。
未命中则 fail-safe 不应用。

bootstrap 合并多个清单时按选中 owner 过滤，避免不同客户的补丁互相污染。

## 决策 8：不用字节码改写与行级改写

目标场景是"大量改函数体"——用完整替代实现（正常 Python 源码）可维护。

- 字节码改写：CPython opcode 在小版本间变化，需按版本做测试矩阵，复杂度最高
- AST 行级改写：`ast.unparse` 不保真（实测行内注释丢失、引号与格式被改写）
- 完整 LibCST 保真改写：重依赖，且无法表达"动态调用"场景

决策 3/4 的方案（静态闭包 + 目标命名空间 exec + discriminator 消歧）已覆盖
"改内部逻辑"的场景，不需要第二套改写体系。

## 决策 9：状态以实际生效为准

目标属性上的补丁标记是"是否生效"的真相源，内部记录只作辅助。
`importlib.reload` 会重建模块对象、旧补丁随之失效；此时按记录判断会误报"已生效"。
占用记录的有效性由占用方自己回答，陈旧占用允许新实例接管。

后导入钩子只在模块首次导入时触发，reload 不重新触发；让状态如实反映现状，
由调用方显式重新 apply，比实现模块重载检测更简单可靠。

## 决策 10：审计与可回滚状态机

每次 apply/reject 记录 owner、target、原因，审计增量可导出。
`transaction()` 上下文在异常时回滚块内新增补丁，保留进入前已应用的单元。
状态机借鉴 git am 的 `ORIG_HEAD` 与 `.git/rebase-apply` 可中断恢复模型。

## 兼容性

- Python >= 3.10
- `tomllib`（3.11+）/ `tomli`（3.10，可选依赖）：配置层
- `wrapt >= 2.5`：后导入钩子与底层属性替换
- `libcst >= 1.0`：依赖闭包分析与无损源码提取
