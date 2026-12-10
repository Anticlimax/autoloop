import type { RunId, ThreadId } from "@t3tools/contracts";
import type { ProviderAdapterV2TurnMessage } from "@t3tools/provider-core/server/ProviderAdapter";
import type { ProviderContinuationRequest } from "@t3tools/provider-core/server/ProviderContinuationRequests";
import * as Effect from "effect/Effect";
import * as Schema from "effect/Schema";
import { FetchHttpClient, HttpClient } from "effect/http";

import { engineOrigin } from "./proxy.ts";

const isDelivered = Schema.is(Schema.Struct({ delivered: Schema.Literal(true) }));

const taskRunDelivered = Effect.fn("AutoLoop.taskRunDelivered")(
  function* (threadId: ThreadId, runId: RunId) {
    const url = yield* Effect.try({
      try: () => new URL("/api/workspace/continuation-status", engineOrigin()),
      catch: () => "invalid-engine-origin" as const,
    });
    url.searchParams.set("thread", threadId);
    url.searchParams.set("run", runId);
    const response = yield* HttpClient.get(url);
    return response.status === 200 && isDelivered(yield* response.json);
  },
  Effect.provide(FetchHttpClient.layer),
  Effect.provideService(FetchHttpClient.RequestInit, { redirect: "error" }),
  Effect.timeout("750 millis"),
  Effect.orElseSucceed(() => false),
);

export function taskSessionWakeGuard(input: {
  readonly threadId: ThreadId;
  readonly runId: RunId | null;
  readonly worktreePath: string | null;
  readonly message: ProviderAdapterV2TurnMessage;
}): ProviderContinuationRequest["dispatchIfCurrent"] {
  const { threadId, runId, message } = input;
  if (runId === null || message.createdBy !== "agent" || message.creationSource !== "mcp") {
    return undefined;
  }
  const initialMessageId = `autoloop-${threadId}`;
  const repairPrefix = `${initialMessageId}-`;
  if (
    message.messageId !== initialMessageId &&
    !(
      input.worktreePath !== null &&
      message.messageId.startsWith(repairPrefix) &&
      message.messageId.length > repairPrefix.length
    )
  ) {
    return undefined;
  }

  // Check at dispatch time so an earlier delivery does not silence a reopened task.
  return (dispatch) =>
    taskRunDelivered(threadId, runId).pipe(
      Effect.flatMap((delivered) => (delivered ? Effect.succeedNone : Effect.asSome(dispatch))),
    );
}
