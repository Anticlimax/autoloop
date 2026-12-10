![AutoLoop · Agent Workbench · Plan / Run / Verify](.github/assets/autoloop-cover.png)

**AutoLoop 是给独立开发者用的本地 AI 开发工作台。** 你写下要交付什么、怎样才算完成。确认计划后，AutoLoop 按依赖给编码 Agent 分派任务，把待你决定的事放进收件箱，并为每次交付保留验收记录。

[录入第一条任务](#录入第一条任务) · [构建工作台](#构建工作台) · [English](README.en.md)

## 一条需求怎样走到交付

假设你想让订单页显示配送状态。接口和页面有先后关系，帮助文档却可以同时改。下面是仓库中调度测试用到的场景。

```mermaid
flowchart LR
    P["确认计划"] --> A["接口提供状态字段"]
    P --> C["更新帮助文档"]
    A -->|字段交付并验收| B["页面显示配送状态"]
```

- **什么可以同时做？** 有空闲执行名额、修改范围也互不冲突时，接口和文档可以同时开工。页面任务会等接口验收通过，再从包含接口改动的版本开始。[查看调度测试](engine/tests/test_confirmed_plan_dispatch.py)
- **什么时候需要我？** 打开工作台的决策收件箱，就能看到哪个任务在等、为什么要现在决定，以及有哪些选项。依赖外部确认的步骤可以等回执，其他就绪任务仍可继续。[查看收件箱](workbench/overlay/apps/web/src/components/autoloop/Inbox.tsx)
- **交付以后能查什么？** 引擎把任务、执行尝试、提交的工作树和验收结果关联起来。回来看一项交付时，可以沿着任务找到当时的证据。[查看交付证据测试](engine/tests/test_workspace_evidence.py)

## 录入第一条任务

准备 Git、Python 3.12+ 和 [uv](https://docs.astral.sh/uv/getting-started/installation/)。在 macOS 或 Linux 的终端里，用刚克隆的仓库做示例项目。这个例子只用本地引擎，无需模型密钥。

```sh
git clone https://github.com/Anticlimax/autoloop.git
cd autoloop/engine
uv sync --locked

git branch autoloop/integration HEAD
demo_state=$(mktemp -d)
uv run autoloop --state "$demo_state" --project demo init --repo .. --slug demo --client-scope local
uv run autoloop --state "$demo_state" --project demo task add "在订单详情显示配送状态"
uv run autoloop --state "$demo_state" --project demo task list
```

最后一条命令会列出刚录入的任务，状态为 `Inbox`。任务保存在 `$demo_state` 指向的临时目录里。想看确认计划后的调度行为，可以在同一目录运行：

```sh
uv run --locked pytest -q tests/test_confirmed_plan_dispatch.py::test_confirmed_dispatch_respects_dependencies_slots_and_scope
```

这组测试分别演示了可以并行、执行名额已满、修改范围重叠三种情况。

## 构建工作台

工作台提供任务看板、依赖图和决策收件箱。仓库将 AutoLoop 的工作台改动单独保存在 [workbench/overlay](workbench/overlay)，构建时再应用到固定的 [T3 Code v0.1.15](https://github.com/pingdotgg/t3code/releases/tag/v0.1.15) 源码。

<details>
<summary><strong>展开本地构建命令</strong></summary>

从仓库根目录运行。准备好 Git、Bash、Node.js 26.14.0 和 Vite+ CLI（<code>vp</code>）。脚本需要联网，并使用一个尚未存在的目标目录。

```sh
mkdir -p .build
bash workbench/materialize.sh .build/t3
cd .build/t3
vp install --frozen-lockfile
vp run --filter @t3tools/web build
vp run --filter t3 build:bundle
```

</details>

## 参与项目

有任务卡住、验收结果和预期不同，或者有想让 AutoLoop 接手的开发流程？欢迎在 [GitHub Issues](https://github.com/Anticlimax/autoloop/issues) 留下最小示例、期望结果和实际结果。

## 许可证

AutoLoop 自有代码采用 [MIT 许可证](LICENSE)。

AutoLoop 工作台是独立项目，与 T3 Tools 无隶属或背书关系。上游材料附有 [T3 Code 许可证](workbench/LICENSE) 和[商标说明](workbench/TRADEMARK.md)。
