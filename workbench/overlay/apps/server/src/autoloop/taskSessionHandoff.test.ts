import { EnvironmentId, RunId, ThreadId } from "@t3tools/contracts";
import { expect, it } from "@effect/vitest";
import * as Effect from "effect/Effect";
import * as FileSystem from "effect/FileSystem";
import { FetchHttpClient } from "effect/http";
import * as Layer from "effect/Layer";
import * as Stream from "effect/Stream";
import * as McpInvocationContext from "../mcp/McpInvocationContext.ts";
import * as McpToolAccess from "../mcp/McpToolAccess.ts";
import { liveThreadShell, liveThreadsLayer } from "../mcp/McpToolAccess.testkit.ts";
import { layer } from "../mcp/toolkits/autoloop/handlers.ts";
import { AutoLoopToolkit } from "../mcp/toolkits/autoloop/tools.ts";
import * as ServerEnvironment from "../environment/ServerEnvironment.ts";
import * as Orchestrator from "../orchestration-v2/Orchestrator.ts";
import * as Project from "../project/ProjectService.ts";

const threadId = ThreadId.make("task-session");
const activeRunId = RunId.make("active-task-run");
const worktreePath = "/worktrees/active-task";
const shell = {
  ...liveThreadShell(threadId, { activeRunId }),
  latestRunId: RunId.make("other-run"),
  worktreePath,
};
const summary = "Candidate committed and focused checks passed.";
const handoff = { action: "handoff", summary } as const;

const setup = Effect.fnUntraced(function* () {
  const requests: Array<{
    path: string;
    method: string | undefined;
    environment: string | null;
    body: unknown;
  }> = [];
  const state: { shell: ReturnType<typeof liveThreadShell>; respond: () => Response } = {
    shell,
    respond: () => Response.json({ status: "checking", candidate: "candidate-commit" }),
  };
  const dependencies = Layer.mergeAll(
    liveThreadsLayer,
    Layer.succeed(ServerEnvironment.ServerEnvironmentIdentity, {
      getEnvironmentId: Effect.succeed(EnvironmentId.make("persistent-runtime")),
    }),
    Layer.mock(Orchestrator.OrchestratorV2)({
      getThreadShell: (id) => Effect.succeed(id === threadId ? state.shell : null),
    }),
    Layer.mock(Project.ProjectService)({}),
    FileSystem.layerNoop({}),
  );
  const toolkit = yield* AutoLoopToolkit.pipe(
    Effect.provide(McpToolAccess.HandlersLayer.layer(layer).pipe(Layer.provide(dependencies))),
  );
  const fetchEngine: typeof fetch = async (url, init) => {
    requests.push({
      path: new URL(String(url)).pathname,
      method: init?.method,
      environment: new Headers(init?.headers).get("X-AutoLoop-Environment-Id"),
      body: await new Response(init?.body).json(),
    });
    return state.respond();
  };
  const call = (input: Parameters<typeof toolkit.handle<"autoloop_tasks">>[1], subagent = false) =>
    toolkit.handle("autoloop_tasks", input).pipe(
      Stream.unwrap,
      Stream.runCollect,
      Effect.map((results) => results.at(-1)?.result),
      Effect.provideService(FetchHttpClient.Fetch, fetchEngine),
      Effect.provideService(McpInvocationContext.McpInvocationContext, {
        environmentId: EnvironmentId.make("test"),
        requestNamespace: "test",
        thread: {
          threadId,
          providerInstanceId: shell.providerInstanceId,
          providerSessionId: "provider-session",
          subagent,
        },
        client: undefined,
        capabilities: new Set(["orchestration"] as const),
        issuedAt: 1,
      }),
      Effect.provide(dependencies),
    );
  const errorMessage = (...args: Parameters<typeof call>) =>
    call(...args).pipe(
      Effect.match({
        onFailure: (error) => error.message,
        onSuccess: () => {
          throw new Error("Expected handoff to fail.");
        },
      }),
    );
  return { call, errorMessage, requests, state };
});

it.effect("hands off only the calling task's active run and forwards the host receipt", () =>
  Effect.gen(function* () {
    const { call, requests, state } = yield* setup();
    const untrusted = {
      ...handoff,
      task: "other-task",
      thread: "other-thread",
      run: "other-run",
      worktree: "/other-worktree",
      shell: "false",
      commit: "other-commit",
    };
    const receipt = { status: "checking", candidate: "candidate-commit" };
    state.respond = () => Response.json(receipt, { status: 202 });
    expect(yield* call(untrusted)).toEqual(receipt);
    const existing = { ...receipt, status: "review", reused: true };
    state.respond = () => Response.json(existing);
    expect(yield* call(handoff)).toEqual(existing);
    const request = {
      path: "/api/workspace/handoff",
      method: "POST",
      environment: "persistent-runtime",
      body: { thread: threadId, run: activeRunId, worktree: worktreePath, summary },
    };
    expect(requests).toEqual([request, request]);
  }),
);

it.effect("requires a summary and a main conversation with an active task worktree", () =>
  Effect.gen(function* () {
    const { errorMessage, requests, state } = yield* setup();
    expect(yield* errorMessage({ action: "handoff" })).toContain("summary");
    yield* errorMessage({ ...handoff, summary: "   " });
    expect(yield* errorMessage(handoff, true)).toContain("main AutoLoop task");
    state.shell = { ...shell, activeRunId: null };
    expect(yield* errorMessage(handoff)).toContain("no active T3 run");
    state.shell = { ...shell, worktreePath: null };
    expect(yield* errorMessage(handoff)).toContain("no task worktree");
    expect(requests).toEqual([]);
  }),
);

it.effect("forwards host failures and keeps session-end handoff available", () =>
  Effect.gen(function* () {
    const { call, errorMessage, state } = yield* setup();
    const unavailable = {
      status: "unavailable",
      candidate: null,
      reason: "Thread is not bound to an AutoLoop task.",
    };
    state.respond = () => Response.json(unavailable);
    expect(yield* call(handoff)).toEqual(unavailable);

    state.respond = () => Response.json({ error: unavailable.reason }, { status: 404 });
    const unbound = yield* errorMessage(handoff);
    expect(unbound).toContain(unavailable.reason);
    expect(unbound).toContain("Finish the conversation normally");

    const rejection = "Candidate changed after its passing check.";
    state.respond = () => Response.json({ error: rejection }, { status: 409 });
    expect(yield* errorMessage(handoff)).toBe(rejection);

    for (const status of [404, 405]) {
      state.respond = () => new Response(null, { status });
      expect(yield* errorMessage(handoff)).toContain("Finish the conversation normally");
    }
  }),
);
