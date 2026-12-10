import * as NodeServices from "@effect/platform-node/NodeServices";
import {
  EnvironmentId,
  MessageId,
  ProjectId,
  type OrchestrationV2Run,
  type OrchestrationV2ThreadShell,
  RunId,
  ThreadId,
} from "@t3tools/contracts";
import { expect, it } from "@effect/vitest";
import * as ConfigProvider from "effect/ConfigProvider";
import * as Deferred from "effect/Deferred";
import * as Effect from "effect/Effect";
import * as Fiber from "effect/Fiber";
import * as TestClock from "effect/testing/TestClock";
import * as FileSystem from "effect/FileSystem";
import { FetchHttpClient, HttpServerRequest, HttpServerResponse } from "effect/http";
import * as Layer from "effect/Layer";
import * as Path from "effect/Path";
import * as Schema from "effect/Schema";
import * as Stream from "effect/Stream";
import * as ServerConfig from "../config.ts";
import * as McpInvocationContext from "../mcp/McpInvocationContext.ts";
import * as McpToolAccess from "../mcp/McpToolAccess.ts";
import {
  idleThreadProjection,
  liveThreadShell,
  liveThreadsLayer,
} from "../mcp/McpToolAccess.testkit.ts";
import { layer } from "../mcp/toolkits/autoloop/handlers.ts";
import { AutoLoopToolkit } from "../mcp/toolkits/autoloop/tools.ts";
import * as ServerEnvironment from "../environment/ServerEnvironment.ts";
import * as Orchestrator from "../orchestration-v2/Orchestrator.ts";
import * as ThreadLaunch from "../orchestration-v2/ThreadLaunchService.ts";
import * as Receipts from "../persistence/OrchestrationCommandReceipts.ts";
import * as Project from "../project/ProjectService.ts";
import * as Providers from "../provider/ProviderRegistry.ts";
import * as ServerSettings from "../serverSettings.ts";
import { forwardAutoLoop, updateWorkspacePickupStatus } from "./proxy.ts";
import { layerTaskSessions, workspaceRequest } from "./taskSessions.ts";

const taskSessionConfig = Layer.mergeAll(
  Path.layer,
  ServerConfig.layerTest("/project", { prefix: "t3-autoloop-session-check-" }).pipe(
    Layer.provide(NodeServices.layer),
  ),
);

const decodePickupStatus = Schema.decodeUnknownEffect(
  Schema.Struct({
    pollState: Schema.Literals(["pending", "healthy", "idle", "problem"]),
    lastPollAt: Schema.NullOr(Schema.String),
    lastEmptyPollAt: Schema.NullOr(Schema.String),
    lastSuccessAt: Schema.NullOr(Schema.String),
    lastFailureReason: Schema.NullOr(Schema.String),
  }),
);

it.effect("checks the calling task's active run and forwards the host result", () =>
  Effect.gen(function* () {
    const callerId = ThreadId.make("task-session");
    const providerInstanceId = liveThreadShell(callerId).providerInstanceId;
    const activeRunId = RunId.make("active-task-run");
    const worktreePath = "/worktrees/active-task";
    const shell = {
      ...liveThreadShell(callerId, { activeRunId }),
      latestRunId: RunId.make("other-run"),
      worktreePath,
    };
    let current: OrchestrationV2ThreadShell = shell;
    const dependencies = Layer.mergeAll(
      liveThreadsLayer,
      Layer.succeed(ServerEnvironment.ServerEnvironmentIdentity, {
        getEnvironmentId: Effect.succeed(EnvironmentId.make("persistent-runtime")),
      }),
      Layer.mock(Orchestrator.OrchestratorV2)({
        getThreadShell: (id) => Effect.succeed(id === callerId ? current : null),
      }),
      Layer.mock(Project.ProjectService)({}),
      FileSystem.layerNoop({}),
    );
    const toolkit = yield* AutoLoopToolkit.pipe(
      Effect.provide(McpToolAccess.HandlersLayer.layer(layer).pipe(Layer.provide(dependencies))),
    );
    const requests: Array<{
      path: string;
      method: string | undefined;
      environment: string | null;
      body: unknown;
    }> = [];
    const receipt = {
      status: "passed",
      reused: false,
      receipt: "verification-receipt",
      candidate: "candidate-commit",
    };
    let respond = () => Response.json(receipt);
    const fetchEngine: typeof fetch = async (url, init) => {
      requests.push({
        path: new URL(String(url)).pathname,
        method: init?.method,
        environment: new Headers(init?.headers).get("X-AutoLoop-Environment-Id"),
        body: await new Response(init?.body).json(),
      });
      return respond();
    };
    const call = (
      input: Parameters<typeof toolkit.handle<"autoloop_tasks">>[1],
      thread: McpInvocationContext.McpThreadCaller = {
        threadId: callerId,
        providerInstanceId,
        providerSessionId: "provider-session",
      },
    ) =>
      toolkit.handle("autoloop_tasks", input).pipe(
        Stream.unwrap,
        Stream.runCollect,
        Effect.map((results) => results.at(-1)?.result),
        Effect.provideService(FetchHttpClient.Fetch, fetchEngine),
        Effect.provideService(McpInvocationContext.McpInvocationContext, {
          environmentId: EnvironmentId.make("test"),
          requestNamespace: "test",
          thread,
          client: undefined,
          capabilities: new Set(["orchestration"] as const),
          issuedAt: 1,
        }),
        Effect.provide(dependencies),
      );
    const check = { action: "check" } as const;
    expect(yield* call({ ...check, task: "untrusted-task" })).toEqual(receipt);
    const reused = { ...receipt, reused: true };
    respond = () => Response.json(reused);
    expect(yield* call(check)).toEqual(reused);
    const request = {
      path: "/api/workspace/check",
      method: "POST",
      environment: "persistent-runtime",
      body: { thread: callerId, run: activeRunId, worktree: worktreePath },
    };
    expect(requests.splice(0)).toEqual([request, request]);

    for (const reason of ["Thread is not bound to an AutoLoop task.", "Unknown AutoLoop run."]) {
      const unavailable = {
        status: "unavailable",
        reused: false,
        receipt: null,
        candidate: null,
        reason,
      };
      respond = () => Response.json(unavailable);
      expect(yield* call(check)).toEqual(unavailable);
    }
    const failed = { ...receipt, status: "failed", receipt: null };
    respond = () => Response.json(failed);
    expect(yield* call(check)).toEqual(failed);
    expect(requests.splice(0)).toEqual([request, request, request]);

    const errorMessage = (input: ReturnType<typeof call>) =>
      input.pipe(Effect.match({ onFailure: (error) => error.message, onSuccess: () => null }));
    respond = () => new Response("Not found", { status: 404 });
    expect(yield* errorMessage(call(check))).toContain("Update AutoLoop Engine");
    expect(requests.splice(0)).toEqual([request]);

    current = { ...shell, worktreePath: null };
    expect(yield* errorMessage(call(check))).toContain("no task worktree");
    current = { ...shell, activeRunId: null };
    expect(yield* errorMessage(call(check))).toContain("no active T3 run");
    expect(
      yield* errorMessage(
        call(check, {
          threadId: callerId,
          providerInstanceId,
          providerSessionId: "child-provider-session",
          subagent: true,
        }),
      ),
    ).toContain("main AutoLoop task conversation");
    expect(requests).toEqual([]);

    respond = () => Response.json({ observation: "registered-observation" });
    expect(yield* call({ action: "observe", observation: "registered-observation" })).toEqual({
      observation: "registered-observation",
    });
    expect(requests).toEqual([
      {
        path: "/api/workspace/observe",
        method: "POST",
        environment: "persistent-runtime",
        body: { thread: callerId, observation: "registered-observation" },
      },
    ]);
  }),
);

it.effect(
  "reports only the original run and its worktree, or a read-only projection diagnostic",
  () =>
    Effect.gen(function* () {
      const threadId = ThreadId.make("waiting-task-session");
      const runId = RunId.make("waiting-task-run");
      const worktree = "/worktrees/waiting-task";
      const shell = {
        ...liveThreadShell(threadId, { activeRunId: runId }),
        worktreePath: worktree,
      };
      const run = {
        id: runId,
        threadId,
        userMessageId: MessageId.make("autoloop-waiting-task-session"),
        status: "waiting",
        modelSelection: shell.modelSelection,
      } as OrchestrationV2Run;
      const job = {
        task: "waiting-task",
        thread: threadId,
        run: runId,
        attempt: "current-attempt",
        status: "waiting",
        phase: "waiting",
        root: "/project",
        base: "0".repeat(40),
        resume_worktree: null,
        mode: "implementation",
        analysis: false,
        sources: {},
        acceptance: [],
        observations: [],
        profile: { provider: "codex", model: "model", effort: "" },
        fallback: null,
        title: "Waiting task",
        request: "Check the task",
        check_worktree: null,
      };
      const cases = [
        { job, local: run, expected: { status: "waiting", phase: "waiting", worktree } },
        { job, local: { ...run, status: "failed" }, expected: { status: "failed", worktree } },
        {
          job,
          local: { ...run, status: "interrupted" },
          expected: { status: "stopped", worktree },
        },
        {
          job: { ...job, root: "/archived", status: "starting" },
          local: run,
          expected: { status: "unavailable", issue: "project_projection_missing" },
        },
        {
          job: { ...job, status: "stopping", thread: ThreadId.make("missing") },
          local: run,
          expected: { status: "unavailable", issue: "thread_projection_missing" },
        },
        {
          job: { ...job, resume_worktree: "/other-worktree" },
          local: run,
          expected: { status: "unavailable", issue: "thread_projection_missing" },
        },
        {
          job: { ...job, status: "starting", run: RunId.make("missing-run") },
          local: run,
          expected: { status: "unavailable", issue: "run_projection_missing" },
        },
        {
          job: { ...job, resume_worktree: worktree, attempt: "repair-attempt" },
          local: run,
          expected: { status: "unavailable", issue: "run_projection_missing" },
        },
      ] as const;
      for (const test of cases) {
        const report = yield* Deferred.make<{ environment: string | null; body: unknown }>();
        const poll = yield* Deferred.make<{ environment: string | null; body: unknown }>();
        const fetchEngine: typeof fetch = async (url, init) => {
          const environment = new Headers(init?.headers).get("X-AutoLoop-Environment-Id");
          if (new URL(String(url)).pathname === "/api/workspace/contract")
            return Response.json({ version: 1 });
          const body: unknown = await new Response(init?.body).json();
          if (new URL(String(url)).pathname === "/api/workspace/poll") {
            Deferred.doneUnsafe(poll, Effect.succeed({ environment, body }));
            return Response.json({ jobs: [test.job], diagnostic: "project_projection_missing" });
          }
          Deferred.doneUnsafe(report, Effect.succeed({ environment, body }));
          return Response.json({ status: "accepted" });
        };
        const dependencies = Layer.mergeAll(
          Layer.mock(Orchestrator.OrchestratorV2)({
            getThreadShell: (id) => Effect.succeed(id === threadId ? shell : null),
            getThreadProjection: () =>
              Effect.succeed({ ...idleThreadProjection(shell), runs: [test.local] }),
          }),
          Layer.mock(Project.ProjectService)({
            listShells: () =>
              Effect.succeed([
                {
                  id: shell.projectId,
                  title: "Project",
                  workspaceRoot: job.root,
                  defaultModelSelection: shell.modelSelection,
                  scripts: [],
                  createdAt: "2026-01-01T00:00:00.000Z",
                  updatedAt: "2026-01-01T00:00:00.000Z",
                },
                {
                  id: ProjectId.make("archived"),
                  title: "Archived",
                  workspaceRoot: "/archived",
                  defaultModelSelection: null,
                  scripts: [],
                  createdAt: "2026-01-01T00:00:00.000Z",
                  updatedAt: "2026-01-01T00:00:00.000Z",
                  archivedAt: "2026-01-02T00:00:00.000Z",
                },
              ]),
          }),
          Layer.succeed(ServerEnvironment.ServerEnvironmentIdentity, {
            getEnvironmentId: Effect.succeed(EnvironmentId.make("persistent-runtime")),
          }),
          FileSystem.layerNoop({}),
          Layer.mock(Providers.ProviderRegistry)({ getProviders: Effect.succeed([]) }),
          Layer.mock(ServerSettings.ServerSettingsService)({}),
          Layer.mock(ThreadLaunch.ThreadLaunchService)({}),
          Layer.mock(Receipts.OrchestrationCommandReceiptRepository)({}),
          taskSessionConfig,
          ConfigProvider.layer(
            ConfigProvider.fromUnknown({ T3_AUTOLOOP_URL: "http://localhost:8765" }),
          ),
        );
        const [pollRequest, reportRequest] = yield* Effect.all([
          Deferred.await(poll),
          Deferred.await(report),
        ]).pipe(
          Effect.provide(layerTaskSessions.pipe(Layer.provide(dependencies))),
          Effect.provideService(FetchHttpClient.Fetch, fetchEngine),
        );
        expect(pollRequest).toEqual({
          environment: "persistent-runtime",
          body: { project_roots: [job.root] },
        });
        expect(reportRequest).toMatchObject({
          environment: "persistent-runtime",
          body: {
            task: test.job.task,
            thread: test.job.thread,
            run: test.job.run,
            attempt: test.job.attempt,
            ...test.expected,
          },
        });
      }
    }),
);

it.effect("preserves history across a partial poll, a healthy empty poll and a new failure", () =>
  Effect.gen(function* () {
    const initial = {
      pollState: "pending",
      lastPollAt: null,
      lastEmptyPollAt: null,
      lastSuccessAt: null,
      lastFailureReason: null,
    } as const;
    updateWorkspacePickupStatus(initial);
    yield* Effect.addFinalizer(() => Effect.sync(() => updateWorkspacePickupStatus(initial)));

    const dependencies = Layer.mergeAll(
      Layer.mock(Orchestrator.OrchestratorV2)({}),
      Layer.mock(Project.ProjectService)({ listShells: () => Effect.succeed([]) }),
      Layer.succeed(ServerEnvironment.ServerEnvironmentIdentity, {
        getEnvironmentId: Effect.succeed(EnvironmentId.make("persistent-runtime")),
      }),
      FileSystem.layerNoop({}),
      Layer.mock(Providers.ProviderRegistry)({}),
      Layer.mock(ServerSettings.ServerSettingsService)({}),
      Layer.mock(ThreadLaunch.ThreadLaunchService)({}),
      Layer.mock(Receipts.OrchestrationCommandReceiptRepository)({}),
      taskSessionConfig,
      ConfigProvider.layer(
        ConfigProvider.fromUnknown({ T3_AUTOLOOP_URL: "http://localhost:8765" }),
      ),
    );
    let diagnostic: string | undefined = "project_projection_missing";
    const fetchEngine: typeof fetch = async (url) =>
      new URL(String(url)).pathname === "/api/workspace/contract"
        ? Response.json({ version: 1 })
        : Response.json({ jobs: [], ...(diagnostic ? { diagnostic } : {}) });
    const readStatus = forwardAutoLoop.pipe(
      Effect.provideService(
        HttpServerRequest.HttpServerRequest,
        HttpServerRequest.fromWeb(
          new Request("http://localhost/api/autoloop/workspace/pickup-status"),
        ),
      ),
      Effect.provide(FetchHttpClient.layer),
      Effect.flatMap((response) => Effect.promise(() => HttpServerResponse.toWeb(response).json())),
      Effect.flatMap(decodePickupStatus),
      Effect.tap(() => Effect.yieldNow),
    );
    const awaitState = (pollState: string) =>
      readStatus.pipe(
        Effect.repeat({ while: (status) => status.pollState !== pollState, times: 100 }),
      );
    yield* Effect.gen(function* () {
      expect(yield* awaitState("problem")).toEqual({
        ...initial,
        pollState: "problem",
        lastFailureReason: "接单主机缺少对应的项目记录",
      });

      diagnostic = undefined;
      yield* TestClock.adjust("2 seconds");
      const healthy = yield* awaitState("idle");
      expect(healthy).toEqual({
        ...initial,
        pollState: "idle",
        lastPollAt: expect.any(String),
        lastEmptyPollAt: expect.any(String),
        lastFailureReason: "接单主机缺少对应的项目记录",
      });

      diagnostic = "workbench_environment_mismatch";
      yield* TestClock.adjust("2 seconds");
      expect(yield* awaitState("problem")).toEqual({
        ...healthy,
        pollState: "problem",
        lastFailureReason: "当前主机的环境身份与 Engine 配置不符",
      });
    }).pipe(
      Effect.provide(layerTaskSessions.pipe(Layer.provide(dependencies))),
      Effect.provideService(FetchHttpClient.Fetch, fetchEngine),
    );
  }),
);

it.effect("distinguishes an Engine poll timeout from a connection failure", () =>
  Effect.gen(function* () {
    const request = (fetch: typeof globalThis.fetch) =>
      Effect.flip(workspaceRequest("workspace/poll")).pipe(
        Effect.provide(FetchHttpClient.layer),
        Effect.provideService(FetchHttpClient.Fetch, fetch),
      );
    const offline = yield* request(() => Promise.reject(new TypeError("offline")));
    expect(offline.message).toBe("读取 Engine 待接任务失败，无法连接");
    const pending = yield* request(() => new Promise<Response>(() => {})).pipe(Effect.forkChild);
    yield* TestClock.adjust("56 seconds");
    expect((yield* Fiber.join(pending)).message).toBe("读取 Engine 待接任务失败，请求超时");
  }),
);
