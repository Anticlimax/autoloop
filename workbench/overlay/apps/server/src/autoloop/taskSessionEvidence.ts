import type { OrchestrationV2ThreadProjection } from "@t3tools/contracts";

const record = (value: unknown): Record<string, unknown> | undefined =>
  typeof value === "object" && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : undefined;

function resultObject(value: unknown): Record<string, unknown> | undefined {
  const object = record(value);
  if (object) return record(object.structuredContent) ?? object;
  if (!Array.isArray(value)) return;
  for (const entry of value) {
    if ((entry?.type === "text" || entry?.type === "inputText") && typeof entry.text === "string") {
      try {
        const parsed = record(JSON.parse(entry.text));
        if (parsed) return parsed;
      } catch {
        // Presentational text is not a structured observation.
      }
    }
  }
  return;
}

export function collectToolEvidence(projection: OrchestrationV2ThreadProjection, runId: string) {
  const result = [];
  for (const item of projection.turnItems) {
    if (
      item.type !== "dynamic_tool" ||
      item.status !== "completed" ||
      item.runId !== runId ||
      item.threadId !== projection.thread.id
    )
      continue;
    if (
      !["t3_code.autoloop_tasks", "mcp__t3_code__autoloop_tasks", "autoloop_tasks"].includes(
        item.toolName ?? "",
      )
    )
      continue;
    const input = record(item.input);
    const observed = record(resultObject(item.output)?.observation);
    if (
      input?.action !== "observe" ||
      !observed ||
      observed.id !== input.observation ||
      observed.thread !== item.threadId ||
      observed.run !== runId
    )
      continue;
    result.push({ ...observed, toolItem: item.id });
  }
  return result;
}
