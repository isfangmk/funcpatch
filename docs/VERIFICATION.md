# 验证记录

所有结果来自真实运行。

## 环境

- 分支 `refactor/manifest-closure`。
- 测试仓库：最小 git 仓库，含间接依赖链 A→B→C；另用 fastapi-users 真实历史（819 commit）做规模验证。
- 12 个测试全过，ruff / basedpyright 0 errors。

## 场景 1：间接依赖链

构造：改动 A 和 C，B 未改；依赖链 A→B→C。

**结果**：manifest 只有 a、c 两个单元（b 未改）；但 a 的依赖闭包
同时含 b 和 c。传递闭包生效，间接依赖不会丢失。

## 场景 2：端到端 apply / revert

部署环境加载 base 版源码，生成 head 版补丁：

```
apply 前: compute(1) = 4
apply: True
apply 后: compute(1) = 6
revert: 1
回滚后: compute(1) = 4
```

注意结果 6 而非"head 版期望值"：replacement 在目标命名空间执行，
依赖（helper / BASE）用的是主干当前值——这是设计意图：
补丁只表达差异，依赖从主干解析。

## 场景 3：两阶段顺序正确性

发现并修复一个关键顺序 bug：先 exec 合成再校验 hash 会因 exec 污染命名空间
导致 hash 必然不匹配。修正为"先校验、再合成"后 apply 成功。

## 场景 4：能力重建验证

- owner 选择：toml [default] 与环境变量 FUNC_PATCH_OWNER，实测命中正确。
- 审计增量：log() 首次 1、再次 0，to_dict 导出正确。
- 两阶段校验：validate_manifest / validate_all 通过。
- 事务回滚：块内异常时新增补丁回滚，进入前状态保留。
- 发现失败可见：补丁模块导入失败记录到 discovery_failures。

## 规模验证

fastapi-users 真实 200 commit 范围：生成 90 个函数级 SymbolUnit，
payload 保留装饰器（LibCST 无损），依赖闭包识别出
`get_oauth_router → generate_state_token → generate_jwt → _get_secret_value` 三层链。

## 场景 5：property 目标（实测修复）

造真实 git commit 改 property getter，setter 保持不变：

```
apply 前: token.value = 5
apply: True
apply 后: token.value = 105
revert: 1
回滚后: token.value = 5
```

过程中修复两个问题：hash 口径（类内方法缩进 vs CST 无缩进，统一 dedent）、
property 合成（只替换 getter，保留原 setter）。已固化为回归测试。

## 场景 6：非描述符装饰器（实测通过）

造真实 git commit 改带 @lru_cache 的函数：

```
apply 前: expensive(5) = 10
apply: True
apply 后: expensive(5) = 15
cache_info 可用: True
```

payload 保留装饰器表达式，exec 在目标命名空间执行后语义完整。

## 场景 7：跨模块依赖 hash 校验（实测通过）

造真实 git commit：只改 core.compute，helper 未改。
清单生成 1 个单元 + 1 个 ExternalRef（app.helpers:helper，带 base hash）。

目标环境 helper 与 base 一致时 apply 成功；
把目标 helper 内容改成不同实现后：

```
apply 拒绝: 外部依赖 hash mismatch expect=ae12b83043de4abf actual=03a98747fa96ef3d
```

补丁不会跑在不同版本的 helper 上，fail-safe 生效。

## 场景 8：300 commit 规模验证

用 fastapi-users 真实仓库（819 commit）的 `HEAD~300..HEAD` 范围验证：

```
耗时: 12.6s
units: 78
externals: 7
uncertainties: 0
```

过程中修复三个规模相关的问题：
- external 不再收集注解里的类型名，只收集真正被调用的 import 名字
  （163 个 → 7 个，耗时 50s → 12.6s）
- external 只对项目内模块生成，标准库/第三方由目标环境提供
- 已是部署单元的符号不再重复作为 external（同一符号不能既 by-value 又 by-reference）

7 个 external 都是类/类型别名（无法取函数源码），phase2 跳过校验——
该范围里真正需要校验的跨模块 helper（generate_jwt / decode_jwt 等）
本身也是改动单元，已由 by-value 覆盖。

## 场景 9：深度审查修复（实测）

两份深度审查报告指出的问题逐条复现并修复：

- **类方法依赖落空**：闭包把类方法引用挂在类名下，而单元路径是 `Class.method`，
  deps 为空。修复后 `Service.process` 正确依赖 `compute`/`helper`。
- **同名参数误算依赖**：`def compute(helper)` 的参数名被算成模块依赖。
  修复后排除参数与局部赋值名。
- **docstring hash 口径**：续行缩进不规则时生成期与运行期 hash 不一致，
  合法补丁被拒。修复为统一 canonical_hash（去 docstring + 归一化缩进），
  真实模块 apply 2→3 成功。
- **strict 失败不回滚**：修复为失败时先 revert_all 再抛异常，实测
  applied/claims 都清零。
- **bootstrap 丢弃 externals/uncertainties**：合并清单时保留全部字段，
  跨模块 hash 校验不再被绕过。
- **低相似度 rename 漏检**：`-M20%` 改为 `-M1%`。
- **exec 命名空间污染/事务嵌套**：实测确认模块级函数的 exec 与 apply_patch
  写同一槽位，revert 后无残留；类方法目标在 module globals 有残留引用，
  但通过类访问的属性已恢复原值。

21 个测试全过，ruff / basedpyright 0 errors。
