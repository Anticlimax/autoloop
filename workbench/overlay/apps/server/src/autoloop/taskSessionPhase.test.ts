import * as NodeAssert from "node:assert/strict";
import type { MessageId, OrchestrationV2Run, OrchestrationV2TurnItem } from "@t3tools/contracts";
import { taskSessionPhase } from "./taskSessionPhase.ts";

const test: (name: string, body: () => void) => void = (
  process.versions.bun ? await import("node:test") : await import("vite-plus/test")
).test;

const run = {
  id: "run" as NonNullable<OrchestrationV2TurnItem["runId"]>,
  threadId: "thread" as OrchestrationV2TurnItem["threadId"],
  activeAttemptId: "attempt" as NonNullable<OrchestrationV2Run["activeAttemptId"]>,
  status: "running" as const,
};
const baseItem = {
  id: "item" as OrchestrationV2TurnItem["id"],
  runId: run.id,
  threadId: run.threadId,
  nodeId: null,
  providerThreadId: null,
  providerTurnId: null,
  nativeItemRef: null,
  parentItemId: null,
  ordinal: 1,
  status: "running",
  title: null,
  startedAt: null,
  completedAt: null,
  updatedAt: undefined!,
} as const;
const tool = { ...baseItem, type: "command_execution", input: "bun test" } as const;
const reasoning = {
  ...baseItem,
  id: "thought" as OrchestrationV2TurnItem["id"],
  type: "reasoning",
  streaming: true,
  text: "Thinking",
} as const;
const phase = (...turnItems: OrchestrationV2TurnItem[]) =>
  taskSessionPhase({ turnItems, providerThreads: [], providerTurns: [] }, run);

test("reports a tool from the bound run while it is executing", () => {
  NodeAssert.equal(phase(tool), "tool");
  NodeAssert.equal(phase(reasoning, tool), "tool");
});

test("clears the tool phase as soon as the projected tool settles", () => {
  const finished = { ...tool, status: "completed" } as const;
  NodeAssert.equal(phase(finished), "running");
  NodeAssert.equal(phase(finished, reasoning), "model");
});

test("ignores active items outside the bound run and thread", () => {
  NodeAssert.equal(
    phase(
      { ...tool, runId: "old-run" as typeof run.id },
      {
        ...tool,
        threadId: "other-thread" as typeof run.threadId,
      },
    ),
    "running",
  );
});

test("ignores tool activity from a superseded attempt of the same run", () => {
  const providerTurnId = "previous-turn" as NonNullable<OrchestrationV2TurnItem["providerTurnId"]>;
  const projection = {
    turnItems: [{ ...tool, providerTurnId }],
    providerThreads: [],
    providerTurns: [
      { id: providerTurnId, runAttemptId: "old-attempt" as typeof run.activeAttemptId },
    ],
  };
  NodeAssert.equal(taskSessionPhase(projection, run), "running");
});

test("preserves the run status during external waits and other lifecycle states", () => {
  const projection = { turnItems: [tool, reasoning], providerThreads: [], providerTurns: [] };
  for (const status of [
    "queued",
    "preparing",
    "starting",
    "waiting",
    "completed",
    "failed",
    "interrupted",
    "cancelled",
    "rolled_back",
  ] as const) {
    NodeAssert.equal(taskSessionPhase(projection, { ...run, status }), status);
  }
  NodeAssert.equal(phase({ ...tool, status: "waiting" }), "running");
  NodeAssert.equal(
    phase(tool, {
      ...baseItem,
      id: "secret" as OrchestrationV2TurnItem["id"],
      type: "secret_request",
      status: "waiting",
      secretStatus: "pending",
      label: "Login",
      reason: "Waiting for input",
    }),
    "running",
  );
});

test("keeps running without foreground evidence", () => {
  NodeAssert.equal(phase(), "running");
  NodeAssert.equal(phase({ ...tool, monitor: true }), "running");
  NodeAssert.equal(phase({ ...reasoning, status: "completed", streaming: false }), "running");
  NodeAssert.equal(
    phase({
      ...baseItem,
      type: "assistant_message",
      delivery: "async",
      messageId: "message" as MessageId,
      streaming: true,
      text: "Background update",
    }),
    "running",
  );
});

test("ignores work that the provider detached from the bound run", () => {
  const providerThreadId = "provider-thread" as NonNullable<
    OrchestrationV2TurnItem["providerThreadId"]
  >;
  const projection = {
    turnItems: [{ ...tool, providerThreadId }],
    providerTurns: [],
    providerThreads: [
      {
        id: providerThreadId,
        pendingBackgroundTasks: [{ taskId: "background", itemId: tool.id, kind: "command" }],
      },
    ],
  } as const;
  NodeAssert.equal(taskSessionPhase(projection, run), "running");
});
