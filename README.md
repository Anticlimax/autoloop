![AutoLoop · Agent Workbench · Plan / Run / Verify](.github/assets/autoloop-cover.png)

**AutoLoop 是给高频多项目开发者用的本地 AI 开发工作台。** 把需求拆成带前后向依赖和并发泳道的活任务图——确定性开发由编码 Agent 按依赖自动跑完，你的注意力只留给真正的业务拍板与 UI 视觉验收。

[核心能力](#核心能力) · [录入第一条任务](#录入第一条任务) · [构建工作台](#构建工作台) · [远程访问](#零-vpn-远程访问ipad--移动端) · [English](README.en.md)

## 一条需求怎样走到交付

假设你想让订单页显示配送状态。接口和页面有先后关系，帮助文档却可以同时改。下面是仓库中调度测试用到的场景。

```mermaid
flowchart LR
    P["确认计划"] --> A["接口提供状态字段"]
    P --> C["更新帮助文档"]
    A -->|字段交付并验收| B["页面显示配送状态"]
```

- **什么可以同时做？** 有空闲执行名额、修改范围也互不冲突时，接口和文档可以同时开工。页面任务会等接口验收通过，再从包含接口改动的版本开始。[查看调度测试](engine/tests/test_confirmed_plan_dispatch.py)
- **什么时候需要我？** 只有遇到真实的业务选型、范围或验收标准分歧时，任务才会进入决策收件箱（过滤掉“是否继续”类礼貌确认噪声），并可配置 Webhook 推送直达手机/iPad。依赖外部确认的步骤等待回执，其他就绪任务继续跑。[查看收件箱](workbench/overlay/apps/web/src/components/autoloop/Inbox.tsx)
- **交付以后能查什么？** 引擎把任务、执行尝试、提交的工作树、行为摘要和验收结果关联起来。回来看一项交付时，可以沿着任务找到当时的证据。[查看交付证据测试](engine/tests/test_workspace_evidence.py)

## 核心能力

- **活任务图（Living Task Graph）**：显式区分 `run_queue`（本期执行）、`roadmap`（二期规划）与 `external_wait`（外部等待）泳道；支持在执行中增量追加子卡或激活二期任务波次，并自动为每张卡提炼 **2 句防漂移行为摘要**，无需翻原始终端日志即可判断是否写偏。
- **UI 视觉检查门禁**：前端与界面类任务支持桌面端 + 移动端双视口截图证据，通过受限同源接口在工作台内缩略图与大图对比，并支持**附批注原地退回重做**（继续在原工作区迭代，无需重开卡）。
- **按天只读归档与 FTS5 检索**：默认关闭自动反思提案噪声，按天沉淀只读 Markdown 归档与 SQLite FTS5 全文索引，可通过 HTTP 接口或只读 MCP 工具 `autoloop_search` 按关键词和日期回溯历史拍板与验收结论。
- **项目无关化接入**：项目回归测试套件通过仓库内 `.autoloop/verification.json`、项目策略或外部配置声明，引擎本身不硬编码任何私有仓库逻辑。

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

工作台提供任务看板、依赖图、视觉检查预览和决策收件箱。仓库将 AutoLoop 的工作台改动收敛保存在 [workbench/overlay](workbench/overlay)，构建时再应用到固定的 [T3 Code v0.1.15](https://github.com/pingdotgg/t3code/releases/tag/v0.1.15) 源码，便于持续与上游同步。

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

## 零 VPN 远程访问（iPad / 移动端）

想在 iPad 或手机上随时远程看任务图、预览视觉截图并完成拍板，推荐使用 **Cloudflare Tunnel + Cloudflare Access + Safari PWA**：

1. 在本机通过 `cloudflared` 建立常驻隧道，将自定义域名反代至本地工作台（无需在手机/iPad 开启 VPN，也不与本机代理冲突）。
2. 在 Cloudflare Zero Trust → Access 为该域名开启身份策略（Email OTP / GitHub / Apple 账号白名单）。
3. 可选配置 `AUTOLOOP_DECISION_WEBHOOK_URL` 与 `AUTOLOOP_PUBLIC_URL`，待拍板时自动推送带收件箱深链的通知。
4. 在 iPad Safari 打开工作台并「添加到主屏幕」，即可作为独立全屏 App 使用。

## 参与项目

有任务卡住、验收结果和预期不同，或者有想让 AutoLoop 接手的开发流程？欢迎在 [GitHub Issues](https://github.com/Anticlimax/autoloop/issues) 留下最小示例、期望结果和实际结果。

## 许可证

AutoLoop 自有代码采用 [MIT 许可证](LICENSE)。

AutoLoop 工作台是独立项目，与 T3 Tools 无隶属或背书关系。上游材料附有 [T3 Code 许可证](workbench/LICENSE) 和[商标说明](workbench/TRADEMARK.md)。
