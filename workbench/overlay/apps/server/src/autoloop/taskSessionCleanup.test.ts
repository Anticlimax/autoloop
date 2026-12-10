import * as NodeAssert from "node:assert/strict";
import * as SecureRandom from "effect/crypto/SecureRandom";
import { MessageId, RunId, ThreadId, type OrchestrationV2Run } from "@t3tools/contracts";
import * as Effect from "effect/Effect";
import * as FileSystem from "effect/FileSystem";
import * as Layer from "effect/Layer";
import * as Path from "effect/Path";
import { FetchHttpClient } from "effect/http";
import type * as ChildProcessSpawner from "effect/process/ChildProcessSpawner";
import { it } from "@effect/vitest";
import * as ServerConfig from "../config.ts";
import { idleThreadProjection, liveThreadShell } from "../mcp/McpToolAccess.testkit.ts";
import * as Projections from "../orchestration-v2/ProjectionStore.ts";
import * as Orchestrator from "../orchestration-v2/Orchestrator.ts";
import * as ProviderSessions from "../orchestration-v2/ProviderSessionManager.ts";
import * as Terminals from "../terminal/Manager.ts";
import * as Git from "../vcs/GitVcsDriver.ts";
import * as Cleanup from "./taskSessionCleanup.ts";

const old = ThreadId.make("old");
const current = ThreadId.make("current");
const runId = RunId.make("old-run");
const worktreePath = "/state/worktrees/repo/t3-old";
const baseShell = liveThreadShell(old, { activeRunId: null });
const project = {
  id: baseShell.projectId,
  title: "Project",
  workspaceRoot: "/repo",
  repositoryIdentity: null,
  faviconPath: null,
  defaultModelSelection: baseShell.modelSelection,
  defaultThreadEnvMode: null,
  scripts: [],
  trackedFolders: [],
  pinnedAt: null,
  archivedAt: null,
  createdAt: "2026-01-01T00:00:00.000Z",
  updatedAt: "2026-01-01T00:00:00.000Z",
};

function sweep(
  options: {
    fetchEngine?: typeof fetch;
    rounds?: number;
    state?: string;
    status?: string;
    integration?: string;
    activeRun?: boolean;
    dirty?: boolean;
    locked?: boolean;
    rerun?: "fresh" | "same";
  } = {},
) {
  return Effect.gen(function* () {
    const shell = {
      ...baseShell,
      worktreePath,
      createdBy: "agent" as const,
      creationSource: "mcp" as const,
    };
    let bound: typeof baseShell = shell;
    const removed: string[] = [];
    const settled: ThreadId[] = [];
    const oldRun = {
      id: runId,
      ordinal: 1,
      status: options.activeRun ? "running" : "completed",
      userMessageId: MessageId.make("autoloop-old"),
    } as OrchestrationV2Run;
    const deps = Layer.mergeAll(
      ServerConfig.layerTest("/repo", "/state").pipe(
        Layer.provide(
          FileSystem.layerNoop({
            exists: () => Effect.succeed(true),
            makeDirectory: () => Effect.void,
            chmod: () => Effect.void,
          }),
        ),
        Layer.provide(Path.layer),
      ),
      SecureRandom.layerWebCrypto,
      Layer.mock(Terminals.TerminalManager)({ listMetadata: Effect.succeed([]) }),
      Layer.mock(ProviderSessions.ProviderSessionManagerV2)({}),
      FileSystem.layerNoop({ realPath: (value) => Effect.succeed(value) }),
      Path.layer,
      Layer.mock(Orchestrator.OrchestratorV2)({
        getThreadShell: (id) =>
          Effect.succeed(
            id === old
              ? bound
              : {
                  ...liveThreadShell(current),
                  worktreePath:
                    options.rerun === "same" ? worktreePath : "/state/worktrees/repo/t3-current",
                },
          ),
        getThreadProjection: () =>
          Effect.succeed({ ...idleThreadProjection(bound), runs: [oldRun] }),
        dispatch: (command) =>
          Effect.sync(() => {
            if (command.type === "thread.workspace.move") {
              NodeAssert.equal(command.expectedWorktreePath, worktreePath);
              NodeAssert.equal(command.worktreePath, null);
              bound = { ...bound, worktreePath: command.worktreePath };
            } else if (command.type === "thread.settle") {
              NodeAssert.equal(command.expectedLatestRunId, runId);
              settled.push(command.threadId);
            }
            return { sequence: 1, storedEvents: [] };
          }),
      }),
      Layer.mock(Projections.ProjectionStoreV2)({
        getThreadWorktreePaths: () =>
          Effect.succeed(
            bound.worktreePath ? [{ threadId: old, worktreePath: bound.worktreePath }] : [],
          ),
      }),
      Layer.mock(Git.GitVcsDriver)({
        execute: ({ args }) =>
          Effect.succeed({
            exitCode: 0 as ChildProcessSpawner.ExitCode,
            stdout:
              args[0] === "status"
                ? options.dirty
                  ? " M changed.ts"
                  : ""
                : [
                    `worktree ${worktreePath}`,
                    "HEAD abc",
                    "branch refs/heads/t3/old",
                    ...(options.locked ? ["locked preserve this"] : []),
                    "",
                    "",
                  ].join("\0"),
            stderr: "",
            stdoutTruncated: false,
            stderrTruncated: false,
          }),
        removeWorktree: ({ path, force }) =>
          Effect.sync(() => {
            NodeAssert.equal(bound.worktreePath, null);
            NodeAssert.notEqual(force, true);
            removed.push(path);
          }),
      }),
    );
    const fetchEngine: typeof fetch = async (url) =>
      new URL(String(url)).pathname === "/api/activity"
        ? Response.json({
            events: [{ task_key: "card" }],
            has_more: false,
            next_before: null,
            next_after: "cursor",
          })
        : Response.json({
            state: options.state ?? "Done",
            availability: { status: options.status ?? "available" },
            ...(options.rerun
              ? {
                  execution: { thread_id: current, run_id: "new-run" },
                  execution_history: [{ thread: old }, { thread: current }],
                }
              : options.state === "Cancelled"
                ? { execution_history: [{ thread: old }] }
                : {
                    execution: {
                      thread_id: old,
                      run_id: runId,
                      integration: options.integration,
                    },
                  }),
          });
    yield* Effect.gen(function* () {
      const cleanup = yield* Cleanup.TaskSessionCleanup;
      for (let i = 0; i < (options.rounds ?? 2); i++) yield* cleanup([project]);
    }).pipe(
      Effect.provide(Cleanup.layer.pipe(Layer.provide(deps))),
      Effect.provideService(FetchHttpClient.Fetch, options.fetchEngine ?? fetchEngine),
    );
    return { bound: bound.worktreePath, removed, settled };
  });
}

const reclaimed = { bound: null, removed: [worktreePath], settled: [old] };
const retained = { bound: worktreePath, removed: [], settled: [] };

it.effect("reclaims completed, integrated and cancelled sessions once", () =>
  Effect.gen(function* () {
    NodeAssert.deepEqual(yield* sweep(), reclaimed);
    NodeAssert.deepEqual(
      yield* sweep({ status: "waiting_for_release", integration: "commit" }),
      reclaimed,
    );
    NodeAssert.deepEqual(yield* sweep({ state: "Cancelled" }), reclaimed);
    NodeAssert.deepEqual(yield* sweep({ status: "waiting_for_integration" }), retained);
  }),
);

it.effect("preserves worktrees with active runs, uncommitted changes or a Git lock", () =>
  Effect.gen(function* () {
    NodeAssert.deepEqual(yield* sweep({ activeRun: true }), retained);
    NodeAssert.deepEqual(yield* sweep({ dirty: true }), retained);
    NodeAssert.deepEqual(yield* sweep({ locked: true }), retained);
  }),
);

it.effect("reclaims only the superseded thread once a rerun has a different worktree", () =>
  Effect.gen(function* () {
    NodeAssert.deepEqual(yield* sweep({ state: "InProgress", rerun: "fresh" }), reclaimed);
    NodeAssert.deepEqual(yield* sweep({ state: "InProgress", rerun: "same" }), retained);
  }),
);

it.effect("bounds history catch-up, stays idle, and wakes a changed task", () =>
  Effect.gen(function* () {
    const cards = Array.from({ length: 216 }, (_, i) => ({ task_key: String(i) }));
    const reads: string[][] = [];
    yield* sweep({
      rounds: 29,
      fetchEngine: async (input) => {
        const url = new URL(String(input));
        if (url.pathname === "/api/activity") {
          const before = url.searchParams.get("before");
          if (!before) reads.push([]);
          const offset = Number(before ?? 0);
          const snapshot = !url.searchParams.has("after");
          const events = snapshot
            ? cards.slice(offset, offset + 100)
            : reads.length === 29
              ? [cards[0]]
              : [];
          return Response.json({
            events,
            next_before: snapshot && offset < 200 ? String(offset + 100) : null,
            next_after: before ? null : "cursor",
            has_more: snapshot && offset < 200,
          });
        }
        const key = url.pathname.split("/").at(-1)!;
        reads.at(-1)!.push(key);
        return Response.json({ state: Number(key) < 141 ? "Done" : "Todo" });
      },
    });
    NodeAssert.ok(reads.every((round) => round.length <= 12));
    NodeAssert.deepEqual(
      reads.slice(0, 18).flat(),
      cards.map((card) => card.task_key),
    );
    NodeAssert.equal(reads.slice(18, 28).flat().length, 0);
    NodeAssert.deepEqual(reads[28], ["0"]);
  }),
);

it.effect("retries a failed detail read with backoff until it succeeds", () =>
  Effect.gen(function* () {
    const attempts: number[] = [];
    let round = 0;
    yield* sweep({
      rounds: 10,
      fetchEngine: async (input) => {
        if (new URL(String(input)).pathname === "/api/activity") {
          round++;
          return Response.json({
            events: round === 1 ? [{ task_key: "retry" }] : [],
            next_before: null,
            next_after: "cursor",
            has_more: false,
          });
        }
        attempts.push(round);
        return attempts.length < 4
          ? new Response(null, { status: 503 })
          : Response.json({ state: "Cancelled" });
      },
    });
    NodeAssert.deepEqual(attempts, [1, 2, 4, 8]);
  }),
);
