# 可运行示例

三个示例分别覆盖一条完整的使用路径，均以同一套「书店」业务为背景：

| 示例 | 展示内容 | 启动命令 |
|---|---|---|
| [showroom](showroom/) | `@patch` 声明、两个 owner 切换、属性/类成员/异步函数、本地助手与替换引用、占用冲突与回滚 | `python -m examples.showroom.run` |
| [gitflow](gitflow/) | 从 git 提交范围经 CLI 生成清单、JSON 往返、盲区审计、只读 check、应用到基线并回滚 | `python -m examples.gitflow.run` |
| [distributed](distributed/) | 独立 pip 发行包通过 entry point 暴露两个 owner 清单，自动发现、部署选择与失败安全 | 先安装插件包，见下方 |

## showroom

演示声明式补丁在进程内的完整生命周期：声明 → 生成清单 → 应用 → 冲突拦截 → 回滚 → 切换 owner。

```bash
python -m examples.showroom.run
```

`acme` 与 `globex` 都替换同一组目标，但实现不同；同一时刻只允许一个注册表占用目标。

## gitflow

在临时 git 仓库里构造「基线 → 定制」两次提交，用 `funcpatch manifest` 生成清单，再在基线模块上验证：

```bash
python -m examples.gitflow.run
```

输出会列出生成的替换单元、静态分析无法判定的盲区（如常量变化、`getattr`），并演示 `funcpatch check` 的只读校验与回滚。

## distributed

补丁以独立发行包 `bookshop-patches` 分发，一个包内通过 entry point 暴露 `acme` 与 `globex` 两份清单。安装后可以用环境变量指定 owner，也可以不指定以观察失败安全行为：

```bash
pip install --no-deps -e examples/distributed/plugin

FUNC_PATCH_OWNER=acme python -m examples.distributed.run
FUNC_PATCH_OWNER=globex python -m examples.distributed.run
python -m examples.distributed.run
```

未安装插件包时示例会提示先执行安装命令。
