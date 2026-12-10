import * as NodeServices from "@effect/platform-node/NodeServices";
import { DEFAULT_SERVER_SETTINGS, EnvironmentId, ThreadId } from "@t3tools/contracts";
import { expect, it } from "@effect/vitest";
import * as ConfigProvider from "effect/ConfigProvider";
import * as Deferred from "effect/Deferred";
import * as Effect from "effect/Effect";
import * as FileSystem from "effect/FileSystem";
import { FetchHttpClient } from "effect/http";
import * as Layer from "effect/Layer";
import * as Path from "effect/Path";
import * as ServerConfig from "../config.ts";
import * as ServerEnvironment from "../environment/ServerEnvironment.ts";
import { idleThreadProjection, liveThreadShell } from "../mcp/McpToolAccess.testkit.ts";
import * as Orchestrator from "../orchestration-v2/Orchestrator.ts";
import * as ThreadLaunch from "../orchestration-v2/ThreadLaunchService.ts";
import * as Receipts from "../persistence/OrchestrationCommandReceipts.ts";
import * as Project from "../project/ProjectService.ts";
import * as Providers from "../provider/ProviderRegistry.ts";
import * as ServerSettings from "../serverSettings.ts";
import { layerTaskSessions } from "./taskSessions.ts";

const threadId = ThreadId.make("delivery-task-session");
const shell = liveThreadShell(threadId);
const job = {
  task: "delivery-task",
  thread: threadId,
  status: "starting",
  root: "/repo",
  base: "0".repeat(40),
  resume_worktree: null,
  check_worktree: null,
  run: null,
  phase: null,
  attempt: "delivery-attempt",
  mode: "implementation",
  analysis: false,
  sources: {},
  acceptance: [],
  observations: [],
  profile: { provider: "codex", model: "model", effort: "" },
  fallback: null,
  title: "Deliver a task",
  request: "Complete the card's requested work.",
};

const launchTask = Effect.fnUntraced(function* (fields: {
  mode?: string;
  analysis?: boolean;
  sources?: Record<string, string>;
  acceptance?: readonly unknown[];
  observations?: readonly unknown[];
}) {
  const launched = yield* Deferred.make<ThreadLaunch.ThreadLaunchInput>();
  const fetchEngine: typeof fetch = async (url) =>
    new URL(String(url)).pathname === "/api/workspace/poll"
      ? Response.json({ jobs: [{ ...job, ...fields }] })
      : Response.json(
          new URL(String(url)).pathname === "/api/workspace/contract"
            ? { version: 1 }
            : { status: "running" },
        );
  const dependencies = Layer.mergeAll(
    Layer.mock(Orchestrator.OrchestratorV2)({ getThreadShell: () => Effect.succeed(null) }),
    Layer.mock(Project.ProjectService)({
      listShells: () =>
        Effect.succeed([
          {
            id: shell.projectId,
            title: "Project",
            workspaceRoot: job.root,
            repositoryIdentity: null,
            faviconPath: null,
            defaultModelSelection: shell.modelSelection,
            defaultThreadEnvMode: null,
            scripts: [],
            trackedFolders: [],
            pinnedAt: null,
            archivedAt: null,
            createdAt: "2026-01-01T00:00:00.000Z",
            updatedAt: "2026-01-01T00:00:00.000Z",
          },
        ]),
    }),
    Layer.succeed(ServerEnvironment.ServerEnvironmentIdentity, {
      getEnvironmentId: Effect.succeed(EnvironmentId.make("persistent-runtime")),
    }),
    FileSystem.layerNoop({}),
    Layer.mock(Providers.ProviderRegistry)({ getProviders: Effect.succeed([]) }),
    Layer.mock(ServerSettings.ServerSettingsService)({
      getSettings: Effect.succeed(DEFAULT_SERVER_SETTINGS),
    }),
    Layer.mock(ThreadLaunch.ThreadLaunchService)({
      launch: (input) =>
        Deferred.succeed(launched, input).pipe(
          Effect.as({ threadId, projection: idleThreadProjection(shell), resumed: false }),
        ),
    }),
    Layer.mock(Receipts.OrchestrationCommandReceiptRepository)({}),
    Path.layer,
    ServerConfig.layerTest(job.root, { prefix: "t3-autoloop-session-delivery-" }).pipe(
      Layer.provide(NodeServices.layer),
    ),
    ConfigProvider.layer(ConfigProvider.fromUnknown({ T3_AUTOLOOP_URL: "http://localhost:8765" })),
  );
  const input = yield* Deferred.await(launched).pipe(
    Effect.provide(layerTaskSessions.pipe(Layer.provide(dependencies))),
    Effect.provideService(FetchHttpClient.Fetch, fetchEngine),
  );
  expect(input.initialMessage?.messageId).toBe("autoloop-delivery-task-session");
  expect(input.initialMessage?.text).toContain(job.request);
  return { text: input.initialMessage?.text ?? "", interactionMode: input.interactionMode };
});

it.effect(
  "instructs implementation sessions to hand off the checked candidate from the task session",
  () =>
    Effect.gen(function* () {
      for (const mode of [undefined, "implementation"] as const) {
        const { text, interactionMode } = yield* launchTask({
          ...(mode === undefined ? {} : { mode }),
          acceptance: [{ id: "focused-test", method: "command" }],
          observations: [{ id: "readback" }],
        });
        expect(interactionMode).toBe("default");
        expect(text).toContain("最终代码候选");
        expect(text).toContain("提交并确保工作树干净");
        expect(text).toContain("由宿主解析本卡已绑定的检查");
        expect(text).toContain("本会话调用 autoloop_tasks(action=check)");
        expect(text).toContain("复用通过回执");
        expect(text).toContain("本任务的同一候选且状态为 passed");
        expect(text).toContain("autoloop_tasks(action=handoff, summary=...)");
        expect(text).toContain("宿主接收后停止编辑和测试");
        expect(text).toContain("简短最终答复");
        expect(text).toContain("未取得通过回执或交回不可用时");
        expect(text).toContain("无需为提前交回补跑新测试或添加检查");
        expect(text).toContain("focused-test");
        expect(text).toContain("readback");
        expect(text).toContain("autoloop_tasks(action=observe, observation=该项id)");
      }
    }),
);

it.effect(
  "keeps analysis, regression, import, and other modes on their original delivery guidance",
  () =>
    Effect.gen(function* () {
      for (const [fields, guidance, interactionMode] of [
        [{ analysis: true, mode: "implementation" }, "按上方正文结构", "plan"],
        [{ mode: "regression" }, "实际命令、输出和未通过断言", "default"],
        [
          { mode: "import", sources: { "file.txt": "0".repeat(40) } },
          "git restore --source=<提交> -- <路径>",
          "default",
        ],
      ] as const) {
        const firstMessage = yield* launchTask(fields);
        expect(firstMessage.interactionMode).toBe(interactionMode);
        expect(firstMessage.text).toContain(guidance);
        expect(firstMessage.text).not.toContain("autoloop_tasks(action=check)");
        expect(firstMessage.text).not.toContain("autoloop_tasks(action=handoff");
      }
    }),
);
