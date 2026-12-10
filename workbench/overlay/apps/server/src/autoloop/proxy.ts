import * as NodeNet from "node:net";
import * as ByteSize from "effect/ByteSize";
import * as HttpIncomingMessage from "effect/http/HttpIncomingMessage";
import * as Effect from "effect/Effect";
import {
  FetchHttpClient,
  HttpClient,
  HttpClientRequest,
  HttpServerRequest,
  HttpServerResponse,
} from "effect/http";
import { taskCopilotRoute } from "./taskCopilot.ts";

const prefix = "/api/autoloop/";
const worktreeReadPath = /^projects\/[\w-]+\/worktrees$/;
const worktreeGcPath = /^projects\/[\w-]+\/worktrees\/gc$/;
const boardProposalReadPath = /^projects\/[\w-]+\/graph\/proposals\/[\w-]{1,100}$/;
const readPath =
  /^(agents|overview|inbox|activity|live-runs|projects|projects\/[\w-]+\/(board|memory|drill|preflight)|tasks\/[\w-]+|intake\/[a-f0-9]{32})$/;
const writePath =
  /^(tasks\/[\w-]+\/(?:update|human-brief)|projects\/[\w-]+\/tasks\/[\w-]+\/(?:stop|recheck|archive)|projects|projects\/[\w-]+\/(update|delete|drill|start|queue|graph|graph\/apply-proposal|graph-analysis)|projects\/[\w-]+\/memory\/[a-f0-9]{32}\/decide|intake|intake\/compile|intake\/[a-f0-9]{32}\/(revise|confirm)|inbox\/[\w-]+\/decide|live-runs\/[\w-]+)$/;

export const workspaceContractPath = "workspace/contract";
const pickupStatusPath = "workspace/pickup-status";

interface WorkspacePickupStatus {
  pollState: "pending" | "healthy" | "idle" | "problem";
  lastPollAt: string | null;
  lastEmptyPollAt: string | null;
  lastSuccessAt: string | null;
  lastFailureReason: string | null;
}

let workspacePickupStatus: WorkspacePickupStatus = {
  pollState: "pending",
  lastPollAt: null,
  lastEmptyPollAt: null,
  lastSuccessAt: null,
  lastFailureReason: null,
};

export function updateWorkspacePickupStatus(update: Partial<WorkspacePickupStatus>) {
  workspacePickupStatus = { ...workspacePickupStatus, ...update };
}

export function isAutoLoopProxyRoute(path: string, method: string) {
  if (method === "POST") {
    return writePath.test(path) || worktreeGcPath.test(path) || !!taskCopilotRoute(path, method);
  }
  return (
    method === "GET" &&
    (path === workspaceContractPath ||
      path === pickupStatusPath ||
      readPath.test(path) ||
      boardProposalReadPath.test(path) ||
      worktreeReadPath.test(path) ||
      !!taskCopilotRoute(path, method))
  );
}

export function autoLoopUpstreamTimeout(path: string) {
  if (path === "intake/compile" || /^tasks\/[\w-]+\/human-brief$/.test(path)) return 55_000;
  return path.endsWith("/drill") || worktreeReadPath.test(path) || worktreeGcPath.test(path)
    ? 55_000
    : 8_000;
}

export const environmentIdHeader = "X-AutoLoop-Environment-Id";

export function engineOrigin() {
  const url = new URL(process.env.T3_AUTOLOOP_URL ?? "http://127.0.0.1:8765");
  if (
    url.protocol !== "http:" ||
    !(
      url.hostname === "localhost" ||
      (NodeNet.isIP(url.hostname) === 4 && url.hostname.startsWith("127."))
    ) ||
    url.username ||
    url.password ||
    url.pathname !== "/" ||
    url.search ||
    url.hash
  ) {
    throw new Error("AutoLoop requires a loopback HTTP origin");
  }
  return url;
}

export const forwardAutoLoop = Effect.gen(function* () {
  const request = yield* HttpServerRequest.HttpServerRequest;
  const url = new URL(request.url, "http://localhost");
  const path = url.pathname.slice(prefix.length);
  const post = request.method === "POST";
  const copilot = taskCopilotRoute(path, request.method);
  if (!url.pathname.startsWith(prefix) || !isAutoLoopProxyRoute(path, request.method)) {
    return HttpServerResponse.jsonUnsafe({ error: "找不到请求的内容" }, { status: 404 });
  }
  if (path === pickupStatusPath) {
    return HttpServerResponse.jsonUnsafe(workspacePickupStatus, {
      headers: { "Cache-Control": "no-store" },
    });
  }
  if (post && request.headers["content-type"]?.split(";")[0]?.trim() !== "application/json") {
    return HttpServerResponse.jsonUnsafe({ error: "需要 JSON 请求" }, { status: 415 });
  }
  const maxBodyBytes = /^tasks\/[\w-]+\/update$/.test(path) ? 65_536 : 16_384;
  const body = post
    ? yield* request.text.pipe(
        Effect.provideService(HttpIncomingMessage.MaxBodySize, ByteSize.bytes(maxBodyBytes)),
      )
    : undefined;
  if (body !== undefined && Buffer.byteLength(body) > maxBodyBytes) {
    return HttpServerResponse.jsonUnsafe({ error: "请求太长" }, { status: 413 });
  }
  return yield* Effect.gen(function* () {
    const upstream = new URL("/api/" + path + url.search, engineOrigin());
    const forwarded = HttpClientRequest.make(post ? "POST" : "GET")(upstream);
    const response = yield* HttpClient.execute(
      body === undefined
        ? forwarded
        : HttpClientRequest.bodyText(forwarded, body, "application/json"),
    );
    return HttpServerResponse.uint8Array(new Uint8Array(yield* response.arrayBuffer), {
      status: response.status,
      headers: {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
      },
    });
  }).pipe(
    Effect.provideService(FetchHttpClient.RequestInit, { redirect: "error" }),
    Effect.timeout(copilot?.timeout ?? autoLoopUpstreamTimeout(path)),
    Effect.orElseSucceed(() =>
      HttpServerResponse.jsonUnsafe(
        { offline: true, error: "AutoLoop 引擎未连接" },
        { status: 503 },
      ),
    ),
  );
});
