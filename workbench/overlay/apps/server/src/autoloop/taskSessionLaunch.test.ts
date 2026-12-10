import { it } from "@effect/vitest";
import {
  CommandId,
  IsoDateTime,
  MessageId,
  NonNegativeInt,
  ProjectId,
  ProviderInstanceId,
  RunId,
  ThreadId,
  type OrchestrationV2Run,
  type OrchestrationV2ThreadProjection,
} from "@t3tools/contracts";
import * as Effect from "effect/Effect";
import * as Layer from "effect/Layer";
import * as Option from "effect/Option";
import { expect } from "vite-plus/test";
import * as Orchestrator from "../orchestration-v2/Orchestrator.ts";
import * as ThreadLaunch from "../orchestration-v2/ThreadLaunchService.ts";
import { PersistenceSqlError } from "../persistence/Errors.ts";
import * as Receipts from "../persistence/OrchestrationCommandReceipts.ts";
import { launchTaskSession } from "./taskSessions.ts";

const threadId = ThreadId.make("task-thread");
const projectId = ProjectId.make("task-project");
const worktreePath = "/worktrees/task";
const messageId = MessageId.make("autoloop-task-thread-attempt-2");
const commandId = CommandId.make("autoloop-launch-task-thread-attempt-2");
const messageCommandId = CommandId.make(`${commandId}:initial-message`);
const input = {
  commandId,
  threadId,
  projectId,
  reuseExistingThread: true,
  title: "Task continuation",
  modelSelection: { instanceId: ProviderInstanceId.make("codex"), model: "model" },
  runtimeMode: "approval-required",
  interactionMode: "default",
  workspaceStrategy: { type: "existing_worktree", worktreePath },
  createdBy: "agent",
  creationSource: "mcp",
  initialMessage: { messageId, text: "Continue the task", attachments: [] },
} as const satisfies ThreadLaunch.ThreadLaunchInput;
const run = {
  id: RunId.make("original-run"),
  threadId,
  userMessageId: messageId,
  status: "preparing",
} as OrchestrationV2Run;
const receipt: Receipts.OrchestrationCommandReceipt = {
  commandId,
  aggregateKind: "thread",
  aggregateId: threadId,
  commandType: "thread.metadata.update",
  acceptedAt: IsoDateTime.make("2026-12-06T00:00:00.000Z"),
  resultSequence: NonNegativeInt.make(1),
  status: "accepted",
  error: null,
};
const originalError = new ThreadLaunch.ThreadLaunchError({
  operation: "dispatch-message",
  commandId,
  projectId,
  threadId,
  cause: "reply lost",
});

function fixture(options?: {
  projection?: OrchestrationV2ThreadProjection;
  claim?: Receipts.OrchestrationCommandReceipt | null;
  messageReceipt?: Receipts.OrchestrationCommandReceipt;
  receiptReadError?: boolean;
  succeedOn?: number;
  persistOnRetry?: boolean;
}) {
  const boundThread = { id: threadId, projectId, worktreePath, archivedAt: null, deletedAt: null };
  const empty = { thread: boundThread, runs: [] } as unknown as OrchestrationV2ThreadProjection;
  const launched = { ...empty, runs: [run] };
  let current = options?.projection ?? empty;
  const launches: ThreadLaunch.ThreadLaunchInput[] = [];
  const reads: CommandId[] = [];
  const launch = launchTaskSession(input).pipe(
    Effect.provide(
      Layer.mergeAll(
        Layer.mock(ThreadLaunch.ThreadLaunchService)({
          launch: (request) =>
            Effect.suspend(() => {
              launches.push(request);
              if (launches.length === options?.succeedOn) {
                return Effect.succeed({ threadId, projection: launched, resumed: false });
              }
              if (launches.length === 2 && options?.persistOnRetry) current = launched;
              return Effect.fail(originalError);
            }),
        }),
        Layer.mock(Orchestrator.OrchestratorV2)({
          getThreadProjection: (id) =>
            Effect.sync(() => {
              expect(id).toBe(threadId);
              return current;
            }),
        }),
        Layer.mock(Receipts.OrchestrationCommandReceiptRepository)({
          getByCommandId: ({ commandId: id }) =>
            Effect.gen(function* () {
              reads.push(id);
              expect([commandId, messageCommandId]).toContain(id);
              if (options?.receiptReadError) {
                return yield* new PersistenceSqlError({ operation: "read launch receipt" });
              }
              return Option.fromNullishOr(
                id === commandId
                  ? options?.claim === null
                    ? null
                    : (options?.claim ?? receipt)
                  : options?.messageReceipt,
              );
            }),
        }),
      ),
    ),
  );
  return { launch, launches, reads, empty };
}

it.effect("uses a single launch on the normal path", () =>
  Effect.gen(function* () {
    const test = fixture({ succeedOn: 1 });
    expect((yield* test.launch).runs).toEqual([run]);
    expect(test.launches).toEqual([input]);
    expect(test.reads).toEqual([]);
  }),
);

it.effect("recovers the exact run after a lost launch reply without redispatching", () =>
  Effect.gen(function* () {
    const { empty } = fixture();
    const other = { ...run, id: RunId.make("unrelated"), userMessageId: MessageId.make("old") };
    const test = fixture({ projection: { ...empty, runs: [other, run] } });
    expect((yield* test.launch).runs.find((item) => item.userMessageId === messageId)).toBe(run);
    expect(test.launches).toEqual([input]);
    expect(test.reads).toEqual([]);
  }),
);

it.effect("resends an accepted partial claim using the original launch request exactly once", () =>
  Effect.gen(function* () {
    const test = fixture({ succeedOn: 2 });
    expect((yield* test.launch).runs).toEqual([run]);
    expect(test.launches).toEqual([input, input]);
    expect(test.reads).toEqual([commandId, messageCommandId]);
  }),
);

it.effect("recovers the run if the one permitted resend also loses its reply", () =>
  Effect.gen(function* () {
    const test = fixture({ persistOnRetry: true });
    expect((yield* test.launch).runs).toEqual([run]);
    expect(test.launches).toEqual([input, input]);
  }),
);

it.effect("preserves the original failure when the one permitted resend cannot prove a run", () =>
  Effect.gen(function* () {
    const test = fixture();
    expect(yield* Effect.flip(test.launch)).toBe(originalError);
    expect(test.launches).toEqual([input, input]);
  }),
);

it.effect("refuses recovery with a rejected, unknown, or unrelated receipt", () =>
  Effect.gen(function* () {
    const messageReceipt = {
      ...receipt,
      commandId: messageCommandId,
      commandType: "message.dispatch",
    };
    for (const options of [
      { claim: { ...receipt, status: "rejected" } },
      { claim: null },
      { receiptReadError: true },
      { claim: { ...receipt, aggregateId: ThreadId.make("other-thread") } },
      { claim: { ...receipt, commandType: "thread.create" } },
      { messageReceipt: { ...messageReceipt, status: "rejected" } },
      { messageReceipt },
    ] as const) {
      const test = fixture(options);
      expect(yield* Effect.flip(test.launch)).toBe(originalError);
      expect(test.launches).toEqual([input]);
    }
  }),
);

it.effect("refuses to resend into a moved, foreign, or busy thread", () =>
  Effect.gen(function* () {
    const { empty } = fixture();
    for (const projection of [
      { ...empty, thread: { ...empty.thread, projectId: ProjectId.make("foreign") }, runs: [run] },
      { ...empty, thread: { ...empty.thread, worktreePath: "/other" }, runs: [run] },
      { ...empty, runs: [{ ...run, userMessageId: MessageId.make("other"), status: "queued" }] },
    ] as const) {
      const test = fixture({ projection });
      expect(yield* Effect.flip(test.launch)).toBe(originalError);
      expect(test.launches).toEqual([input]);
    }
  }),
);
