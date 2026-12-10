import {
  createEnvironmentCommand,
  runAtomCommand,
  squashAtomCommandFailure,
} from "@t3tools/client-runtime/state/runtime";
import { executeAutoLoopRequest } from "@t3tools/client-runtime/state/autoloop";
import type { EnvironmentId } from "@t3tools/contracts";
import { AsyncResult } from "effect/reactivity";

import { connectionAtomRuntime } from "../../connection/runtime";
import { appAtomRegistry } from "../../rpc/atomRegistry";

export type AutoLoopFetch = (path: string, init?: RequestInit) => Promise<Response>;

const request = createEnvironmentCommand(connectionAtomRuntime, {
  label: "autoloop:request",
  execute: executeAutoLoopRequest,
});

export function autoLoopFetch(environmentId: EnvironmentId): AutoLoopFetch {
  return async (path, init) => {
    if (
      !path.startsWith("/") ||
      path.startsWith("//") ||
      (typeof init?.body !== "undefined" && typeof init.body !== "string")
    ) {
      throw new Error("Invalid AutoLoop request");
    }
    const result = await runAtomCommand(
      appAtomRegistry,
      request,
      {
        environmentId,
        input: { path, ...(typeof init?.body === "string" ? { body: init.body } : {}) },
      },
      {
        reportFailure: false,
        reportDefect: false,
        ...(init?.signal ? { signal: init.signal } : {}),
      },
    );
    if (AsyncResult.isSuccess(result)) return result.value;
    throw (
      (AsyncResult.isFailure(result) ? squashAtomCommandFailure(result) : undefined) ??
      new Error("AutoLoop 暂时无法连接")
    );
  };
}

export async function autoLoopJson<A>(
  fetch: AutoLoopFetch,
  path: string,
  body?: object,
  signal?: AbortSignal,
): Promise<A> {
  const response = await fetch(path, {
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    ...(signal === undefined ? {} : { signal }),
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error ?? "AutoLoop 暂时无法连接");
  return data as A;
}
