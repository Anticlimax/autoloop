![AutoLoop · Agent Workbench · Plan / Run / Verify](.github/assets/autoloop-cover.png)

**AutoLoop is a local workbench for developers coordinating coding agents.** Write down what you want to ship and how you'll check it. Once you confirm the plan, AutoLoop schedules tasks as their dependencies clear, collects decisions in an inbox, and keeps a record of what passed acceptance.

[Create your first task](#create-your-first-task) · [Build the workbench](#build-the-workbench) · [简体中文](README.md)

## How a change gets delivered

Say you want an order page to show delivery status. The page depends on a new API field, while the help article can change independently. This example follows the scheduler test in the repository.

```mermaid
flowchart LR
    P["Confirm plan"] --> A["Add status field to API"]
    P --> C["Update help article"]
    A -->|Field delivered and verified| B["Show status on order page"]
```

- **What can run in parallel?** The API and help tasks can start together when execution slots are available and their write scopes are disjoint. The page task waits for the field to pass acceptance, then starts from a revision that includes it. [Scheduler tests](engine/tests/test_confirmed_plan_dispatch.py)
- **When do I need to step in?** The decision inbox shows which task needs you, why the decision matters now, and which options you have. A step awaiting external confirmation can wait for a receipt while other ready work continues. [Decision inbox](workbench/overlay/apps/web/src/components/autoloop/Inbox.tsx)
- **What can I check afterward?** The engine ties a task to its execution attempts, the worktree submitted for review, and the acceptance result. Follow the task to inspect its delivery evidence. [Evidence tests](engine/tests/test_workspace_evidence.py)

## Create your first task

You'll need Git, Python 3.12+, and [uv](https://docs.astral.sh/uv/getting-started/installation/). In a macOS or Linux shell, use a fresh clone as the demo project. This example runs locally without a model API key.

```sh
git clone https://github.com/Anticlimax/autoloop.git
cd autoloop/engine
uv sync --locked

git branch autoloop/integration HEAD
demo_state=$(mktemp -d)
uv run autoloop --state "$demo_state" --project demo init --repo .. --slug demo --client-scope local
uv run autoloop --state "$demo_state" --project demo task add "Show delivery status on the order page"
uv run autoloop --state "$demo_state" --project demo task list
```

The final command lists your task in the `Inbox` state. Its ledger lives in the temporary directory referenced by `$demo_state`. To see what happens after plan confirmation, run the scheduler example from the same directory.

```sh
uv run --locked pytest -q tests/test_confirmed_plan_dispatch.py::test_confirmed_dispatch_respects_dependencies_slots_and_scope
```

The three cases cover parallel execution, a full project slot, and overlapping write scopes.

## Build the workbench

The workbench includes a task board, a dependency graph, and a decision inbox. Its source changes live in [workbench/overlay](workbench/overlay). The build starts from a pinned [T3 Code v0.1.15](https://github.com/pingdotgg/t3code/releases/tag/v0.1.15) checkout and applies the overlay.

<details>
<summary><strong>Show local build commands</strong></summary>

Start in the repository root with Git, Bash, Node.js 26.14.0, and the Vite+ CLI (<code>vp</code>). The script needs network access and a destination directory that does not yet exist.

```sh
mkdir -p .build
bash workbench/materialize.sh .build/t3
cd .build/t3
vp install --frozen-lockfile
vp run --filter @t3tools/web build
vp run --filter t3 build:bundle
```

</details>

## Get involved

If a task gets stuck, an acceptance result surprises you, or you have a workflow you'd like AutoLoop to handle, share a small example with the expected and actual outcomes in [GitHub Issues](https://github.com/Anticlimax/autoloop/issues).

## License

AutoLoop’s own code is available under the [MIT License](LICENSE).

The AutoLoop workbench is an independent project and is not affiliated with or endorsed by T3 Tools. Upstream materials carry the [T3 Code license](workbench/LICENSE) and [trademark notice](workbench/TRADEMARK.md).
