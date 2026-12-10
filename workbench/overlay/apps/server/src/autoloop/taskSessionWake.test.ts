import * as NodeServices from "@effect/platform-node/NodeServices";
import { assert, describe, it } from "@effect/vitest";
import { MessageId, withMessageSenderNote } from "@t3tools/contracts";
import * as IdAllocator from "@t3tools/provider-core/server/IdAllocator";
import * as ProviderContinuationRequests from "@t3tools/provider-core/server/ProviderContinuationRequests";
import {
  materializeReplayTranscriptWorkspace,
  readProviderReplayTranscript,
} from "@t3tools/provider-testing/replayTranscript";
import { checkpointWorkspace } from "@t3tools/provider-testing/replayWorkspace";
import * as Deferred from "effect/Deferred";
import * as Effect from "effect/Effect";
import * as Layer from "effect/Layer";
import * as Option from "effect/Option";
import * as Predicate from "effect/Predicate";
import * as Stream from "effect/Stream";
import { vi } from "vite-plus/test";

import { CodexOrchestratorReplayHarness } from "../orchestration-v2/Adapters/CodexAdapterV2.testkit.ts";
import * as EffectWorker from "../orchestration-v2/EffectWorker.ts";
import { materializeReplayTranscriptRuntimeInstructions } from "../orchestration-v2/testkit/ReplayRuntimeInstructions.ts";
import * as Orchestrator from "../orchestration-v2/Orchestrator.ts";
import { layerProviderReplay } from "../orchestration-v2/testkit/ProviderReplayHarness.ts";
import {
  CODEX_MODEL_SELECTION,
  COMMAND_OUTPUT_STREAMING_PROMPT,
  WORKSPACE_NEVER_POLICY,
  materializeFixtureInput,
} from "../orchestration-v2/testkit/fixtures/shared.ts";
import { commandOutputStreamingInput } from "../orchestration-v2/testkit/fixtures/command_output_streaming/input.ts";

const harness = CodexOrchestratorReplayHarness;

describe("AutoLoop Codex command wake", () => {
  it.live.each([
    { name: "delivered initial run", message: "initial", response: true, wakes: false },
    { name: "delivered same-thread repair", message: "repair", response: true, wakes: false },
    { name: "awaiting delivery or reopened", message: "initial", response: false, wakes: true },
    { name: "ordinary run on the same thread", message: "ordinary", response: true, wakes: true },
    { name: "truthy but unconfirmed response", message: "initial", response: "true", wakes: true },
    { name: "old Engine", message: "initial", response: 404, wakes: true },
    { name: "unavailable Engine", message: "initial", response: null, wakes: true },
  ] as const)("$name", ({ message, response, wakes }) =>
    Effect.gen(function* () {
      const raw = yield* readProviderReplayTranscript(
        new URL(
          "../orchestration-v2/testkit/fixtures/command_output_streaming/codex_transcript.ndjson",
          import.meta.url,
        ),
      );
      const completion = raw.entries.find(
        (entry) =>
          entry.type === "emit_inbound" &&
          entry.label === "item/completed" &&
          Predicate.isObject(entry.frame) &&
          Predicate.isObject(entry.frame.params) &&
          Predicate.isObject(entry.frame.params.item) &&
          entry.frame.params.item.type === "commandExecution",
      );
      if (completion === undefined)
        return yield* Effect.die("Missing command completion in Codex replay");
      const workspace = yield* checkpointWorkspace("autoloop-task-session-wake");
      const source =
        message === "ordinary"
          ? ({ createdBy: "user", creationSource: "web" } as const)
          : ({ createdBy: "agent", creationSource: "mcp" } as const);
      const transcript = yield* harness.decodeTranscript(
        materializeReplayTranscriptRuntimeInstructions(
          materializeReplayTranscriptWorkspace(
            {
              ...raw,
              entries: raw.entries.flatMap((entry) => {
                if (entry === completion || entry.type === "runtime_exit") return [];
                // Replay the recorded receipt after Codex has settled the original turn.
                if (entry.label === "turn/completed") return [entry, completion];
                if (
                  entry.type === "expect_outbound" &&
                  entry.label === "turn/start" &&
                  Predicate.isObject(entry.frame) &&
                  Predicate.isObject(entry.frame.params)
                ) {
                  return [
                    {
                      ...entry,
                      frame: {
                        ...entry.frame,
                        params: {
                          ...entry.frame.params,
                          input: [
                            {
                              type: "text",
                              text: withMessageSenderNote(source, COMMAND_OUTPUT_STREAMING_PROMPT),
                            },
                          ],
                        },
                      },
                    },
                  ];
                }
                return [entry];
              }),
            },
            workspace,
          ),
          { driver: harness.driver, model: CODEX_MODEL_SELECTION.model },
        ),
      );
      const fixture = yield* materializeFixtureInput({
        scenario: transcript.scenario,
        fixtureInput: commandOutputStreamingInput(),
        driver: harness.driver,
        modelSelection: CODEX_MODEL_SELECTION,
      });
      const command = fixture.commands.find((command) => command.type === "message.dispatch");
      const create = fixture.commands.find((command) => command.type === "thread.create");
      if (create === undefined || command === undefined) {
        return yield* Effect.die("Missing source thread or message in Codex replay");
      }
      const threadId = create.threadId;
      const messageId = MessageId.make(
        message === "ordinary"
          ? "active-user-input"
          : `autoloop-${threadId}${message === "repair" ? "-repair-2" : ""}`,
      );
      const drained = yield* Deferred.make<void>();
      const layer = layerProviderReplay(
        {
          name: transcript.scenario,
          transcript,
          commands: [],
          runtimePolicyOverride: { ...WORKSPACE_NEVER_POLICY, cwd: workspace },
        },
        {
          ...harness,
          makeProviderAdapterRegistryLayer: (transcript, options) =>
            Layer.unwrap(
              Effect.gen(function* () {
                const requests = yield* ProviderContinuationRequests.ProviderContinuationRequests;
                return harness.makeProviderAdapterRegistryLayer(transcript, options).pipe(
                  Layer.provide(
                    Layer.succeed(ProviderContinuationRequests.ProviderContinuationRequests, {
                      ...requests,
                      offer: (request) =>
                        requests.offer(request).pipe(
                          // The worker processes this marker after the real command wake.
                          Effect.andThen(
                            requests.offer({
                              ...request,
                              dispatchIfCurrent: () =>
                                Deferred.succeed(drained, undefined).pipe(Effect.as(Option.none())),
                            }),
                          ),
                        ),
                    }),
                  ),
                );
              }),
            ),
        },
        { runContinuationWorker: true },
      );

      yield* Effect.gen(function* () {
        using fetch = vi.spyOn(globalThis, "fetch").mockImplementation(async () => {
          if (response === null) throw new TypeError("Engine offline");
          if (response === 404) return new Response("Not found", { status: 404 });
          return Response.json({ delivered: response });
        });
        const orchestrator = yield* Orchestrator.OrchestratorV2;
        const worker = yield* EffectWorker.OrchestrationEffectWorkerV2;
        yield* orchestrator.dispatch(
          message === "repair" ? { ...create, worktreePath: workspace } : create,
        );
        const dispatched = yield* orchestrator.dispatch({
          ...command,
          messageId,
          ...source,
        });
        yield* worker.drain();
        const run = dispatched.storedEvents.find(
          ({ event }) => event.type === "run.created",
        )?.event;
        if (run?.type !== "run.created") return yield* Effect.die("Missing source run");
        const completionEvent = yield* orchestrator
          .streamStoredEventsFrom({
            threadId,
            afterSequence: dispatched.sequence,
          })
          .pipe(
            Stream.filter(
              ({ event }) =>
                (event.type === "turn-item.updated" &&
                  event.payload.type === "command_execution" &&
                  event.payload.status === "completed") ||
                (event.type === "run.updated" && event.payload.status === "failed"),
            ),
            Stream.runHead,
          );
        if (Option.isSome(completionEvent) && completionEvent.value.event.type === "run.updated") {
          const failed = yield* orchestrator.getThreadProjection(threadId);
          return yield* Effect.die(
            failed.turnItems
              .flatMap((item) => (item.type === "error" ? [item.failure.message] : []))
              .join("\n") || JSON.stringify(completionEvent.value.event.payload),
          );
        }
        yield* Deferred.await(drained);
        const projection = yield* orchestrator.getThreadProjection(threadId);
        const commands = projection.turnItems.filter((item) => item.type === "command_execution");
        assert.lengthOf(commands, 1);
        assert.equal(commands[0]?.runId, run.payload.id);
        assert.equal(commands[0]?.status, "completed");
        assert.equal(commands[0]?.exitCode, 0);
        assert.include(commands[0]?.input ?? "", "progress 100%%");
        assert.include(commands[0]?.output ?? "", "progress 100%");
        assert.lengthOf(projection.runs, wakes ? 2 : 1);
        const wake = projection.messages.find(
          (item) => item.notification?.source.kind === "command",
        );
        assert.equal(wake !== undefined, wakes);
        if (message === "ordinary") {
          assert.equal(fetch.mock.calls.length, 0);
        } else {
          assert.equal(fetch.mock.calls.length, 1);
          const [url, options] = fetch.mock.calls[0]!;
          assert.equal(options?.method, "GET");
          assert.equal(new URL(String(url)).pathname, "/api/workspace/continuation-status");
          assert.deepEqual(Object.fromEntries(new URL(String(url)).searchParams), {
            thread: threadId,
            run: run.payload.id,
          });
        }
      }).pipe(Effect.provide(layer));
    }).pipe(Effect.provide(Layer.merge(IdAllocator.layer, NodeServices.layer)), Effect.scoped),
  );
});
