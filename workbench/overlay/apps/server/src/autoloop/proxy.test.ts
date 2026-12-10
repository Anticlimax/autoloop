import { it } from "@effect/vitest";
import * as Effect from "effect/Effect";
import { FetchHttpClient, HttpServerRequest, HttpServerResponse } from "effect/http";
import { describe, expect, vi } from "vite-plus/test";
import {
  autoLoopUpstreamTimeout,
  forwardAutoLoop,
  isAutoLoopProxyRoute,
  updateWorkspacePickupStatus,
} from "./proxy.ts";

describe("AutoLoop proxy", () => {
  it.each(["intake/compile", "projects/example-1/graph/apply-proposal", "projects/p/worktrees/gc"])(
    "permits only POST on %s",
    (path) => {
      expect(isAutoLoopProxyRoute(path, "POST")).toBe(true);
      expect(isAutoLoopProxyRoute(path, "GET")).toBe(false);
      expect(isAutoLoopProxyRoute(path, "PUT")).toBe(false);
      expect(isAutoLoopProxyRoute(path + "/extra", "POST")).toBe(false);
      expect(isAutoLoopProxyRoute(path + "-all", "POST")).toBe(false);
    },
  );

  it("only allows GET for the worktree inventory", () => {
    const path = "projects/p/worktrees";
    expect(isAutoLoopProxyRoute(path, "GET")).toBe(true);
    expect(isAutoLoopProxyRoute(path, "POST")).toBe(false);
    expect(isAutoLoopProxyRoute(`${path}/extra`, "GET")).toBe(false);
  });

  it.each([
    ["workspace/contract", ["GET"]],
    ["workspace/pickup-status", ["GET"]],
    ["workspace/poll", []],
    ["workspace/report", []],
    ["workspace/handoff", []],
    ["workspace/continuation-status", []],
    ["workspace/check", []],
    ["workspace/observe", []],
    ["workspace/unknown", []],
  ] as const)("enforces the public proxy boundary for %s", (path, allowed) => {
    for (const method of ["GET", "POST", "PUT", "HEAD"]) {
      expect(isAutoLoopProxyRoute(path, method)).toBe(allowed.some((entry) => entry === method));
      expect(isAutoLoopProxyRoute(path + "/extra", method)).toBe(false);
    }
  });

  it.effect("forwards the Engine contract GET on the exact v1 path", () =>
    Effect.gen(function* () {
      const request = HttpServerRequest.fromWeb(
        new Request("http://localhost/api/autoloop/workspace/contract"),
      );
      const engineFetch = vi.fn<typeof fetch>(async () => Response.json({ version: 1 }));
      const forwarded = yield* forwardAutoLoop.pipe(
        Effect.provideService(HttpServerRequest.HttpServerRequest, request),
        Effect.provide(FetchHttpClient.layer),
        Effect.provideService(FetchHttpClient.Fetch, engineFetch),
      );
      const [url, init] = engineFetch.mock.calls[0]!;
      expect(new URL(String(url)).pathname).toBe("/api/workspace/contract");
      expect(init?.method).toBe("GET");
      expect(yield* Effect.promise(() => HttpServerResponse.toWeb(forwarded).json())).toEqual({
        version: 1,
      });
    }),
  );

  it.effect("forwards the task integration query on the existing read route", () =>
    Effect.gen(function* () {
      const task = "a".repeat(64);
      const request = HttpServerRequest.fromWeb(
        new Request(`http://localhost/api/autoloop/tasks/${task}?integration=1`, {
          headers: { Authorization: "Bearer fixture" },
        }),
      );
      const engineFetch = vi.fn<typeof fetch>(async () => Response.json({ execution: {} }));
      const forwarded = yield* forwardAutoLoop.pipe(
        Effect.provideService(HttpServerRequest.HttpServerRequest, request),
        Effect.provide(FetchHttpClient.layer),
        Effect.provideService(FetchHttpClient.Fetch, engineFetch),
      );
      const [url, init] = engineFetch.mock.calls[0]!;
      const upstream = new URL(String(url));
      expect(upstream.pathname + upstream.search).toBe(`/api/tasks/${task}?integration=1`);
      expect(init?.method).toBe("GET");
      expect(new Headers(init?.headers).has("Authorization")).toBe(false);
      expect(HttpServerResponse.toWeb(forwarded).status).toBe(200);
      expect(isAutoLoopProxyRoute(`tasks/${task}`, "POST")).toBe(false);
    }),
  );

  it.effect("serves pickup status from T3 when the Engine cannot be reached", () =>
    Effect.gen(function* () {
      yield* Effect.addFinalizer(() =>
        Effect.sync(() =>
          updateWorkspacePickupStatus({
            pollState: "pending",
            lastSuccessAt: null,
            lastFailureReason: null,
          }),
        ),
      );
      const lastSuccessAt = "2026-12-08T16:00:00.000Z";
      const lastFailureReason = "Engine 协议不兼容，工作台要求 v1，实际为 v2";
      updateWorkspacePickupStatus({ pollState: "problem", lastFailureReason });
      updateWorkspacePickupStatus({ lastSuccessAt });
      const request = HttpServerRequest.fromWeb(
        new Request("http://localhost/api/autoloop/workspace/pickup-status"),
      );
      const engineFetch = vi.fn<typeof fetch>(async () => {
        throw new Error("Engine offline");
      });
      const forwarded = yield* forwardAutoLoop.pipe(
        Effect.provideService(HttpServerRequest.HttpServerRequest, request),
        Effect.provide(FetchHttpClient.layer),
        Effect.provideService(FetchHttpClient.Fetch, engineFetch),
      );
      const response = HttpServerResponse.toWeb(forwarded);
      expect(engineFetch).not.toHaveBeenCalled();
      expect(response.headers.get("Cache-Control")).toBe("no-store");
      expect(yield* Effect.promise(() => response.json())).toEqual({
        pollState: "problem",
        lastPollAt: null,
        lastEmptyPollAt: null,
        lastSuccessAt,
        lastFailureReason,
      });
    }),
  );

  it("allows reading a project proposal and rejects write aliases and malformed keys", () => {
    const path = `projects/example-1/graph/proposals/${"a".repeat(64)}`;
    expect(isAutoLoopProxyRoute(path, "GET")).toBe(true);
    expect(isAutoLoopProxyRoute(path, "POST")).toBe(false);
    expect(isAutoLoopProxyRoute(`${path}/apply`, "POST")).toBe(false);
    expect(isAutoLoopProxyRoute(`${path}%2Fextra`, "GET")).toBe(false);
    expect(
      isAutoLoopProxyRoute(`projects/example-1/graph/proposals/${"a".repeat(101)}`, "GET"),
    ).toBe(false);
  });

  it.effect.each([
    {
      operation: "health",
      status: 200,
      result: { active_count: 1, pending_gc_count: 1, archived_count: 0, archived: [] },
    },
    { operation: "health", status: 404, result: { error: "Unknown route" } },
    { operation: "preview", status: 200, result: { candidates: [{ path: "/idle" }] } },
    { operation: "apply", status: 200, result: { removed_count: 1, pruned_metadata_count: 0 } },
  ])("forwards worktree $operation and preserves HTTP $status", ({ operation, status, result }) =>
    Effect.gen(function* () {
      const method = operation === "health" ? "GET" : "POST";
      const body = method === "POST" ? JSON.stringify({ action: operation }) : undefined;
      const path = method === "GET" ? "projects/p/worktrees" : "projects/p/worktrees/gc";
      const request = HttpServerRequest.fromWeb(
        new Request(`http://localhost/api/autoloop/${path}`, {
          method,
          ...(body === undefined ? {} : { body, headers: { "Content-Type": "application/json" } }),
        }),
      );
      const engineFetch = vi.fn<typeof fetch>(async () => Response.json(result, { status }));
      const forwarded = yield* forwardAutoLoop.pipe(
        Effect.provideService(HttpServerRequest.HttpServerRequest, request),
        Effect.provide(FetchHttpClient.layer),
        Effect.provideService(FetchHttpClient.Fetch, engineFetch),
      );
      const [url, init] = engineFetch.mock.calls[0]!;
      expect(new URL(String(url)).pathname).toBe(`/api/${path}`);
      expect(init?.method).toBe(method);
      if (body) expect(yield* Effect.promise(() => new Response(init?.body).text())).toBe(body);
      const response = HttpServerResponse.toWeb(forwarded);
      expect(response.status).toBe(status);
      expect(yield* Effect.promise(() => response.json())).toEqual(result);
    }),
  );

  it("covers the Engine execution budgets while bounding other routes", () => {
    expect(autoLoopUpstreamTimeout("intake/compile")).toBe(55_000);
    expect(autoLoopUpstreamTimeout("tasks/case-1/human-brief")).toBe(55_000);
    expect(autoLoopUpstreamTimeout("projects/p/worktrees")).toBe(55_000);
    expect(autoLoopUpstreamTimeout("projects/p/worktrees/gc")).toBe(55_000);
    expect(autoLoopUpstreamTimeout("projects/example-1/graph/apply-proposal")).toBe(8_000);
    expect(autoLoopUpstreamTimeout("intake/compile-extra")).toBe(8_000);
  });
});
