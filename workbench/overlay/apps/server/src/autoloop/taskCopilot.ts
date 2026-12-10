const endpoint = /^tasks\/[\w-]+\/(notes|ask|propose-edit|apply-proposal)$/;

export function taskCopilotRoute(path: string, method: string) {
  const operation = endpoint.exec(path)?.[1];
  if (!operation || (method !== "POST" && !(method === "GET" && operation === "notes"))) {
    return undefined;
  }
  return {
    // The Engine's model call can take up to 45 seconds.
    timeout: operation === "ask" || operation === "propose-edit" ? 55_000 : 8_000,
  };
}
