import { it } from "@effect/vitest";
import type { OrchestrationV2ThreadProjection } from "@t3tools/contracts";
import * as Effect from "effect/Effect";
import { FetchHttpClient } from "effect/http";
import { describe, expect, vi } from "vite-plus/test";
import {
  decodeWorkspacePoll,
  decodeWorkspaceReport,
  parseWorkspaceProfile,
  pollWorkspace,
  runtimeBusinessChoice,
} from "./taskSessions.ts";

// Vendored from Engine contracts/workspace-v1 so standalone worktrees test the same wire examples.
import pollSamples from "./fixtures/workspace-v1/poll-response.examples.json" with { type: "json" };
import reportSamples from "./fixtures/workspace-v1/report-response.examples.json" with { type: "json" };
const sampleJob = pollSamples[0]!.jobs[0]!;

describe("Engine workspace contract v1", () => {
  it.effect("decodes the published poll and report examples", () =>
    Effect.gen(function* () {
      for (const sample of pollSamples) {
        expect(yield* decodeWorkspacePoll(sample)).toEqual(sample);
      }
      for (const sample of reportSamples) {
        expect(yield* decodeWorkspaceReport(sample)).toEqual(sample);
      }
      expect(parseWorkspaceProfile(sampleJob.profile)).toEqual({
        provider: "account",
        model: "codex",
        effort: "",
      });
    }),
  );

  it.effect("preserves the model and effort in the deployed Engine's structured profiles", () =>
    Effect.gen(function* () {
      const profile = { provider: "codex", model: "gpt-6.2-sol", effort: "high" };
      const fallback = { provider: "claude", model: "haiku", effort: "low" };
      const { jobs } = yield* decodeWorkspacePoll({ jobs: [{ ...sampleJob, profile, fallback }] });
      expect(parseWorkspaceProfile(jobs[0]!.profile)).toEqual(profile);
      expect(jobs[0]!.fallback).toEqual(fallback);
    }),
  );

  it.effect("rejects incomplete jobs, invalid paths, and reports missing a diagnostic", () =>
    Effect.gen(function* () {
      const missingAttempt = { ...sampleJob, attempt: undefined };
      for (const job of [missingAttempt, { ...sampleJob, root: "relative/path" }]) {
        expect(yield* Effect.result(decodeWorkspacePoll({ jobs: [job] }))).toMatchObject({
          _tag: "Failure",
        });
      }
      expect(yield* Effect.result(decodeWorkspaceReport({ status: "unavailable" }))).toMatchObject({
        _tag: "Failure",
      });
    }),
  );

  it.effect("checks v1 before the first poll and after Engine changes version", () =>
    Effect.gen(function* () {
      let version = 1;
      const engineFetch = vi.fn<typeof fetch>(async (url) =>
        new URL(String(url)).pathname === "/api/workspace/contract"
          ? Response.json({ version })
          : Response.json(pollSamples[0]),
      );
      const poll = pollWorkspace("workbench-17", [sampleJob.root]).pipe(
        Effect.provide(FetchHttpClient.layer),
        Effect.provideService(FetchHttpClient.Fetch, engineFetch),
      );
      expect(yield* poll).toEqual(pollSamples[0]);
      version = 2;
      expect(yield* Effect.flip(poll)).toMatchObject({
        message: expect.stringContaining("要求 v1，实际为 v2"),
      });
      version = 1;
      expect(yield* poll).toEqual(pollSamples[0]);
      expect(
        engineFetch.mock.calls.map(([url, init]) => [init?.method, new URL(String(url)).pathname]),
      ).toEqual([
        ["GET", "/api/workspace/contract"],
        ["POST", "/api/workspace/poll"],
        ["GET", "/api/workspace/contract"],
        ["GET", "/api/workspace/contract"],
        ["POST", "/api/workspace/poll"],
      ]);
      const [, request] = engineFetch.mock.calls[1]!;
      expect(new Headers(request?.headers).get("X-AutoLoop-Environment-Id")).toBe("workbench-17");
      expect(yield* Effect.promise(() => new Response(request?.body).json())).toEqual({
        project_roots: ["/workspaces/sample"],
      });
    }),
  );

  it.effect.each([
    { status: 200, body: { version: "1" }, reason: "未返回有效版本" },
    { status: 404, body: { error: "Unknown route" }, reason: "HTTP 404" },
  ])("stops pickup if the handshake returns $reason", ({ status, body, reason }) =>
    Effect.gen(function* () {
      const engineFetch = vi.fn<typeof fetch>(async () => Response.json(body, { status }));
      const failure = yield* Effect.flip(
        pollWorkspace("workbench-17", []).pipe(
          Effect.provide(FetchHttpClient.layer),
          Effect.provideService(FetchHttpClient.Fetch, engineFetch),
        ),
      );
      expect(failure.message).toContain(reason);
      expect(engineFetch).toHaveBeenCalledTimes(1);
    }),
  );
});

it.effect("preserves a business answer for exactly the original waiting request", () =>
  Effect.gen(function* () {
    const source = { request: "request-42", question_id: "pricing", run: "run-17" };
    const answer = { gate: "gate-42", value: "order", source };
    const job = {
      ...sampleJob,
      status: "waiting",
      run: source.run,
      business_request: source.request,
      business_answer: answer,
    };
    const decoded = yield* decodeWorkspacePoll({ jobs: [job] });
    expect(decoded.jobs).toEqual([job]);
  }),
);

it("projects only marked business decisions on the pending run and preserves native option values", () => {
  const question = {
    id: "pricing",
    header: "business: Changes the freight amount on the receipt",
    question: "Which pricing basis applies?",
    options: [
      { label: "Per tonne (Recommended)", description: "Tonnes times the rate" },
      { label: "Per order", value: "order", description: "One rate per order" },
    ],
  };
  const projection = {
    turnItems: [
      {
        type: "user_input_request",
        runId: "run-17",
        requestId: "request-42",
        questions: [question],
      },
    ],
    runtimeRequests: [
      {
        id: "request-42",
        kind: "user_input",
        status: "pending",
        responseCapability: { type: "live" },
      },
    ],
  };
  const read = (run: string) =>
    runtimeBusinessChoice(projection as unknown as OrchestrationV2ThreadProjection, run);
  expect(read("other-run")).toBeUndefined();
  expect(read("run-17")).toMatchObject({
    request: "request-42",
    question_id: "pricing",
    nativeOptions: [
      { value: "Per tonne", nativeValue: "Per tonne (Recommended)" },
      { value: "order", nativeValue: "order" },
    ],
    choice: { recommended: "Per tonne" },
  });
  question.header = "Confirm whether to retry a check";
  expect(read("run-17")).toBeUndefined();
  projection.runtimeRequests[0]!.responseCapability.type = "message";
  question.header = "Question";
  question.question = "business: Changes the freight amount\nWhich pricing basis applies?";
  expect(read("run-17")?.choice.question).toBe("Which pricing basis applies?");
  question.question = "business: 影响运费结果。按吨还是按整单计算？";
  expect(read("run-17")?.choice).toMatchObject({
    impact: "影响运费结果",
    question: "按吨还是按整单计算？",
  });
  projection.runtimeRequests[0]!.status = "expired";
  expect(read("run-17")).toBeUndefined();
});
