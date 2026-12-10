import { CommandId, ThreadId, type OrchestrationProjectShell } from "@t3tools/contracts";
import * as Context from "effect/Context";
import * as SecureRandom from "effect/crypto/SecureRandom";
import * as Layer from "effect/Layer";
import * as Effect from "effect/Effect";
import * as FileSystem from "effect/FileSystem";
import * as Path from "effect/Path";
import * as Schema from "effect/Schema";
import { FetchHttpClient, HttpClient } from "effect/http";
import * as ServerConfig from "../config.ts";
import * as Projections from "../orchestration-v2/ProjectionStore.ts";
import * as Orchestrator from "../orchestration-v2/Orchestrator.ts";
import * as ProviderSessions from "../orchestration-v2/ProviderSessionManager.ts";
import * as Terminals from "../terminal/Manager.ts";
import * as Git from "../vcs/GitVcsDriver.ts";
import { engineOrigin } from "./proxy.ts";

const Activity = Schema.Struct({
  events: Schema.Array(Schema.Struct({ task_key: Schema.String })),
  next_before: Schema.NullOr(Schema.String),
  next_after: Schema.NullOr(Schema.String),
  has_more: Schema.Boolean,
});
const Task = Schema.Struct({
  state: Schema.String,
  execution: Schema.optional(
    Schema.Struct({
      thread_id: Schema.optional(Schema.NullOr(Schema.String)),
      run_id: Schema.optional(Schema.NullOr(Schema.String)),
      worktree: Schema.optional(Schema.NullOr(Schema.String)),
      integration: Schema.optional(Schema.NullOr(Schema.String)),
    }),
  ),
  execution_history: Schema.optional(
    Schema.Array(Schema.Struct({ thread: Schema.NullOr(Schema.String) })),
  ),
  availability: Schema.optional(
    Schema.Struct({
      status: Schema.String,
      integration: Schema.optional(Schema.NullOr(Schema.String)),
    }),
  ),
});

function taskSessionCloseout(task: typeof Task.Type) {
  const terminal =
    task.state === "Cancelled" ||
    (task.state === "Done" &&
      (task.availability?.status === "available" ||
        Boolean(task.availability?.integration || task.execution?.integration)));
  const current = task.execution?.thread_id;
  const prior = [
    ...new Set(
      task.execution_history?.flatMap(({ thread }) =>
        thread && thread !== current ? [ThreadId.make(thread)] : [],
      ) ?? [],
    ),
  ];
  return {
    terminal,
    current: current ? ThreadId.make(current) : null,
    run: task.execution?.run_id,
    worktree: task.execution?.worktree,
    prior,
  };
}

const read = Effect.fn("AutoLoop.readCloseout")(function* (
  pathname: string,
  query?: URLSearchParams,
) {
  const url = new URL(pathname, engineOrigin());
  if (query) url.search = query.toString();
  const response = yield* HttpClient.get(url);
  if (response.status !== 200) return undefined;
  return yield* response.json;
}, Effect.timeout("8 seconds"));

const make = Effect.gen(function* () {
  const orchestrator = yield* Orchestrator.OrchestratorV2;
  const git = yield* Git.GitVcsDriver;
  const projections = yield* Projections.ProjectionStoreV2;
  const fs = yield* FileSystem.FileSystem;
  const path = yield* Path.Path;
  const config = yield* ServerConfig.ServerConfig;
  const terminals = yield* Terminals.TerminalManager;
  const sessions = yield* ProviderSessions.ProviderSessionManagerV2;
  const random = yield* SecureRandom.SecureRandom;
  // Task activity wakes a card immediately. A bounded retry also covers local
  // changes (an unlocked worktree, for example) that emit no Engine event.
  const pending = new Map<string, { due: number; delay: number }>();
  let round = 0;
  let after: string | null = null;

  const canonical = (value: string) =>
    fs.realPath(value).pipe(Effect.orElseSucceed(() => path.resolve(value)));
  const within = (root: string, value: string) => {
    const relative = path.relative(root, value);
    return (
      relative === "" ||
      (!path.isAbsolute(relative) && relative !== ".." && !relative.startsWith(".." + path.sep))
    );
  };

  const clean = Effect.fn("AutoLoop.cleanTaskWorktree")(function* (
    threadId: ThreadId,
    projects: ReadonlyArray<OrchestrationProjectShell>,
    replacement: string | null,
    expectedRun?: string | null,
    expectedPath?: string | null,
  ) {
    const shell = yield* orchestrator.getThreadShell(threadId);
    if (!shell?.worktreePath || shell.deletedAt !== null || shell.archivedAt !== null) return true;
    if (
      shell.createdBy !== "agent" ||
      shell.creationSource !== "mcp" ||
      shell.activeRunId !== null ||
      shell.pendingRuntimeRequest !== null ||
      (shell.pendingBackgroundTasks?.length ?? 0) > 0
    )
      return;
    const project = projects.find((item) => item.id === shell.projectId);
    if (!project || shell.pinnedAt != null || shell.settledOverride === "active") return;
    const target = yield* fs.realPath(shell.worktreePath);
    const managed = yield* fs.realPath(config.worktreesDir);
    if (
      target === managed ||
      !within(managed, target) ||
      target !==
        path.join(
          yield* fs.realPath(path.dirname(shell.worktreePath)),
          path.basename(shell.worktreePath),
        ) ||
      (replacement !== null && target === replacement) ||
      (expectedPath && target !== (yield* canonical(expectedPath)))
    )
      return;

    const projection = yield* orchestrator.getThreadProjection(threadId);
    if (
      projection.thread.worktreePath !== shell.worktreePath ||
      Orchestrator.threadHasUnfinishedWork(projection) ||
      projection.providerThreads.some(
        (provider) => (provider.pendingBackgroundTasks?.length ?? 0) > 0,
      )
    )
      return;
    const latestRun = projection.runs.reduce<(typeof projection.runs)[number] | undefined>(
      (latest, run) => (!latest || run.ordinal > latest.ordinal ? run : latest),
      undefined,
    );
    if (
      !latestRun ||
      (expectedRun && latestRun.id !== expectedRun) ||
      (latestRun.userMessageId !== `autoloop-${threadId}` &&
        !latestRun.userMessageId.startsWith(`autoloop-${threadId}-`))
    )
      return;
    for (const session of projection.providerSessions) {
      if (yield* sessions.isLive(session.id)) return;
    }
    for (const item of projects) {
      if (within(target, yield* canonical(item.workspaceRoot))) return;
    }

    const occupied = Effect.fn("AutoLoop.taskWorktreeOccupied")(function* (excludeOwner: boolean) {
      const bindings = yield* projections.getThreadWorktreePaths({ includeArchived: true });
      for (const binding of bindings) {
        if (
          (!excludeOwner || binding.threadId !== threadId) &&
          within(target, yield* canonical(binding.worktreePath))
        )
          return true;
      }
      for (const terminal of yield* terminals.listMetadata) {
        if (
          (terminal.status === "starting" || terminal.status === "running") &&
          (within(target, yield* canonical(terminal.cwd)) ||
            (terminal.worktreePath !== null &&
              within(target, yield* canonical(terminal.worktreePath))))
        )
          return true;
      }
      return false;
    });

    const status = yield* git.execute({
      operation: "AutoLoop.inspectTaskWorktree",
      cwd: target,
      args: ["status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"],
    });
    if (status.exitCode !== 0 || status.stdoutTruncated || status.stdout.length > 0) return;
    const registrations = yield* git.execute({
      operation: "AutoLoop.listTaskWorktrees",
      cwd: project.workspaceRoot,
      args: ["worktree", "list", "--porcelain", "-z"],
    });
    if (registrations.exitCode !== 0 || registrations.stdoutTruncated) return;
    const registration = registrations.stdout
      .split("\0\0")
      .map((entry) => entry.split("\0"))
      .find((entry) => entry[0] === "worktree " + target);
    if (
      !registration?.some((field) => field.startsWith("branch refs/heads/t3/")) ||
      registration.some((field) => field === "locked" || field.startsWith("locked ")) ||
      (yield* occupied(true))
    )
      return;

    yield* orchestrator.dispatch({
      type: "thread.workspace.move",
      commandId: CommandId.make(`autoloop-release-${threadId}-${yield* random.uuidV4()}`),
      threadId,
      projectId: shell.projectId,
      worktreePath: null,
      expectedProjectId: shell.projectId,
      expectedWorktreePath: shell.worktreePath,
    });
    yield* orchestrator.dispatch({
      type: "thread.settle",
      commandId: CommandId.make(`autoloop-settle-${latestRun.id}`),
      threadId,
      expectedLatestRunId: latestRun.id,
    });
    // The branch keeps the commits. Git still refuses dirty or locked checkouts at removal time.
    if (!(yield* occupied(false))) {
      yield* git
        .removeWorktree({ cwd: project.workspaceRoot, path: target })
        .pipe(
          Effect.catch(() =>
            Effect.logWarning("AutoLoop left a detached worktree for GC", { threadId }),
          ),
        );
    }
    return true;
  });

  return Effect.fn("AutoLoop.closeTaskSessions")(
    function* (projects: ReadonlyArray<OrchestrationProjectShell>) {
      // The board omits cancelled cards. Activity discovers their keys, and task detail
      // supplies the current state and all attempts, including after a server restart.
      round++;
      let before: string | null = null;
      let nextAfter: string | null = after;
      let more = false;
      do {
        const query = new URLSearchParams({ limit: "100" });
        if (before) query.set("before", before);
        else if (nextAfter) query.set("after", nextAfter);
        const page = yield* read("/api/activity", query).pipe(
          Effect.flatMap(Schema.decodeUnknownEffect(Activity)),
        );
        for (const event of page.events) pending.set(event.task_key, { due: round, delay: 1 });
        before = page.next_before;
        if (page.next_after) nextAfter = page.next_after;
        more = page.has_more && (before !== null || after !== null);
      } while (more);
      after = nextAfter;
      const batch = [];
      for (const entry of pending) {
        if (entry[1].due <= round) batch.push(entry);
        if (batch.length === 12) break;
      }
      yield* Effect.forEach(
        batch,
        ([key, retry]) =>
          Effect.gen(function* () {
            // Move retries behind other queued work, including after HTTP failures.
            pending.delete(key);
            pending.set(key, { due: round + retry.delay, delay: Math.min(60, retry.delay * 2) });
            const task = yield* read("/api/tasks/" + encodeURIComponent(key)).pipe(
              Effect.flatMap(Schema.decodeUnknownEffect(Task)),
            );
            const { terminal, current, run, worktree, prior } = taskSessionCloseout(task);
            if (!current && prior.length === 0) {
              pending.delete(key);
              return;
            }
            if (terminal) {
              let closed =
                !current || Boolean(run && (yield* clean(current, projects, null, run, worktree)));
              for (const thread of prior) {
                const retired = yield* clean(thread, projects, null);
                if (!retired) closed = false;
              }
              if (closed) pending.delete(key);
            } else if (current && prior.length) {
              const currentShell = yield* orchestrator.getThreadShell(current);
              if (!currentShell?.worktreePath) return;
              const replacement = yield* fs.realPath(currentShell.worktreePath);
              for (const thread of prior)
                yield* clean(thread, projects, replacement).pipe(Effect.ignore);
            }
          }).pipe(Effect.ignore),
        { concurrency: 2, discard: true },
      );
    },
    (effect) =>
      effect.pipe(
        Effect.tapError(() =>
          Effect.sync(() => {
            after = null;
          }),
        ),
      ),
    Effect.provide(FetchHttpClient.layer),
    Effect.provideService(FetchHttpClient.RequestInit, { redirect: "error" }),
  );
});

export class TaskSessionCleanup extends Context.Service<
  TaskSessionCleanup,
  Effect.Success<typeof make>
>()("t3/autoloop/taskSessionCleanup") {}

export const layer = Layer.effect(TaskSessionCleanup, make);
