import type {
  OrchestrationV2ProviderThread,
  OrchestrationV2ProviderTurn,
  OrchestrationV2Run,
  OrchestrationV2TurnItem,
} from "@t3tools/contracts";

const toolTypes: ReadonlySet<OrchestrationV2TurnItem["type"]> = new Set([
  "command_execution",
  "dynamic_tool",
  "file_change",
  "file_search",
  "web_search",
]);

export function taskSessionPhase(
  projection: {
    readonly turnItems: ReadonlyArray<OrchestrationV2TurnItem>;
    readonly providerThreads: ReadonlyArray<
      Pick<OrchestrationV2ProviderThread, "id" | "pendingBackgroundTasks">
    >;
    readonly providerTurns: ReadonlyArray<Pick<OrchestrationV2ProviderTurn, "id" | "runAttemptId">>;
  },
  run: Pick<OrchestrationV2Run, "id" | "threadId" | "status" | "activeAttemptId">,
) {
  if (run.status !== "running") return run.status;

  let phase: "running" | "model" | "tool" = run.status;
  for (const item of projection.turnItems) {
    if (
      item.runId !== run.id ||
      item.threadId !== run.threadId ||
      item.completedAt !== null ||
      (item.status !== "running" && item.status !== "waiting")
    )
      continue;
    if (item.providerTurnId !== null && run.activeAttemptId !== null) {
      const attemptId = projection.providerTurns.find(
        (turn) => turn.id === item.providerTurnId,
      )?.runAttemptId;
      if (attemptId != null && attemptId !== run.activeAttemptId) continue;
    }
    if (
      item.status === "waiting" &&
      (item.type === "approval_request" ||
        item.type === "secret_request" ||
        (item.type === "user_input_request" && item.responseMode !== "message"))
    )
      return run.status;
    if (item.status !== "running" || phase === "tool") continue;
    if (item.type === "assistant_message" || item.type === "reasoning") {
      if (item.streaming && (item.type === "reasoning" || item.delivery !== "async"))
        phase = "model";
      continue;
    }
    if (
      !toolTypes.has(item.type) ||
      (item.type === "command_execution" && item.monitor) ||
      (item.type === "dynamic_tool" && item.toolName === "Monitor")
    ) {
      continue;
    }
    const nativeItemId = item.nativeItemRef?.nativeId;
    const inBackground = projection.providerThreads.some(
      (thread) =>
        thread.id === item.providerThreadId &&
        thread.pendingBackgroundTasks?.some(
          (task) =>
            task.itemId === item.id ||
            (nativeItemId != null && (task.nativeItemId ?? task.taskId) === nativeItemId),
        ),
    );
    if (!inBackground) phase = "tool";
  }
  return phase;
}
