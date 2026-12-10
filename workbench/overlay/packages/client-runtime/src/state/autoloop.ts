import * as Effect from "effect/Effect";
import { HttpClient, HttpClientError, HttpClientRequest } from "effect/http";
import { executeConnectedEnvironmentHttpRequest } from "./environmentHttpAuth.ts";

const root = "/api/autoloop";
export function autoLoopRequestTimeout(path: string) {
  return path === "/intake/compile" ||
    /^\/tasks\/[\w-]+\/human-brief$/.test(path) ||
    /^\/projects\/[\w-]+\/worktrees(?:\/gc)?$/.test(path) ||
    /\/(?:drill|ask|propose-edit)$/.test(path)
    ? 60_000
    : 10_000;
}

export function executeAutoLoopRequest(input: { path: string; body?: string }) {
  const method = input.body === undefined ? "GET" : "POST";
  return executeConnectedEnvironmentHttpRequest<
    "metadata",
    Response,
    HttpClientError.HttpClientError,
    HttpClient.HttpClient
  >({
    method,
    group: "metadata",
    url: (urls) => new URL(root + input.path, urls.descriptor()).href,
    timeoutMs: autoLoopRequestTimeout(input.path),
    requestInit: { cache: "no-store", redirect: "error" },
    isUnauthorizedResponse: (result: Response) => result.status === 401,
    request: Effect.fn("autoloop.http.request")(function* ({ headers, requestUrl }) {
      const request = HttpClientRequest.make(method)(requestUrl, { headers: { ...headers } });
      const response = yield* HttpClient.execute(
        input.body === undefined
          ? request
          : HttpClientRequest.bodyText(request, input.body, "application/json"),
      );
      return new Response(yield* response.text, { status: response.status });
    }),
  });
}
