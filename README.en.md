![AutoLoop · Agent Workbench · Plan / Run / Verify](.github/assets/autoloop-cover.png)

**AutoLoop is a local AI development workbench for solo and multi-project builders.** Turn specs into a living task graph with explicit dependencies and parallel lanes—let coding agents finish deterministic work unattended, and keep your attention strictly for real business decisions and visual sign-off.

[Key capabilities](#key-capabilities) · [Create your first task](#create-your-first-task) · [Build the workbench](#build-the-workbench) · [Remote access](#vpn-free-remote-access-ipad--mobile) · [简体中文](README.md)

## How a change gets delivered

Say you want an order page to show delivery status. The page depends on a new API field, while the help article can change independently. This example follows the scheduler test in the repository.

```mermaid
flowchart LR
    P["Confirm plan"] --> A["Add status field to API"]
    P --> C["Update help article"]
    A -->|Field delivered and verified| B["Show status on order page"]
```

- **What can run in parallel?** The API and help tasks can start together when execution slots are available and their write scopes are disjoint. The page task waits for the field to pass acceptance, then starts from a revision that includes it. [Scheduler tests](engine/tests/test_confirmed_plan_dispatch.py)
- **When do I need to step in?** Only genuine product, scope, or acceptance tradeoffs open a gate in the decision inbox (non-binding "should I continue?" prompts are filtered automatically), with optional Webhook push straight to your phone or iPad. Steps awaiting external input pause without blocking unrelated ready work. [Decision inbox](workbench/overlay/apps/web/src/components/autoloop/Inbox.tsx)
- **What can I check afterward?** The engine ties each task to its execution attempts, submitted worktree, concise behavior summary, and acceptance result. Follow any task to inspect its delivery evidence. [Evidence tests](engine/tests/test_workspace_evidence.py)

## Key capabilities

- **Living Task Graph**: Separates `run_queue` (active execution), `roadmap` (deferred scope), and `external_wait` lanes; supports incremental child tasks or activating deferred waves, plus a **2-sentence behavior summary** on every handoff so you can spot drift without reading raw logs.
- **UI Visual Checkpoint Gate**: Captures desktop and mobile viewport screenshots for UI deliverables, previews them side-by-side inside the workbench via a restricted same-origin endpoint, and supports **in-place visual rework with annotations** inside the existing workspace.
- **Daily Read-Only Archive & FTS5 Search**: Replaces noisy auto-generated proposals with daily read-only Markdown archives and a SQLite FTS5 index, searchable via HTTP or the read-only `autoloop_search` MCP tool.
- **Project-Agnostic Verification**: Regression suites are declared per repository via `.autoloop/verification.json`, project policy, or external configuration—no hardcoded project suites in the engine.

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

The workbench includes a task board, dependency graph, visual checkpoint preview, and decision inbox. Its source changes are kept minimal inside [workbench/overlay](workbench/overlay) and applied on top of a pinned [T3 Code v0.1.15](https://github.com/pingdotgg/t3code/releases/tag/v0.1.15) checkout so upstream updates stay manageable.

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

## VPN-Free Remote Access (iPad / Mobile)

To inspect the task graph, review UI screenshots, and approve decision gates from an iPad or phone without running a local VPN:

1. Run a persistent `cloudflared` tunnel on your host forwarding a custom hostname to your local workbench.
2. Protect the hostname with Cloudflare Zero Trust Access (Email OTP, GitHub, or Apple allowlist).
3. Optionally set `AUTOLOOP_DECISION_WEBHOOK_URL` and `AUTOLOOP_PUBLIC_URL` to receive push notifications with a deep link to the decision inbox.
4. Open the workbench in iPad Safari and tap **Add to Home Screen** for a full-screen PWA experience.

## Get involved

If a task gets stuck, an acceptance result surprises you, or you have a workflow you'd like AutoLoop to handle, share a small example with the expected and actual outcomes in [GitHub Issues](https://github.com/Anticlimax/autoloop/issues).

## License

AutoLoop’s own code is available under the [MIT License](LICENSE).

The AutoLoop workbench is an independent project and is not affiliated with or endorsed by T3 Tools. Upstream materials carry the [T3 Code license](workbench/LICENSE) and [trademark notice](workbench/TRADEMARK.md).
