import type { EnvironmentId, ThreadId } from "@t3tools/contracts";
import { createContext, useContext } from "react";
import {
  taskFocus,
  type CompiledSpec,
  type TaskGraph,
  type GraphAnalysis,
  type GraphChange,
  type GraphDraft,
  type TaskFocus,
} from "./model";
import { newRequestId } from "./requestId";
import type { AutoLoopFetch } from "./transport";
import {
  businessText,
  columnKeys,
  eventTones,
  plainTaskText,
  taskBriefFields,
  type ActivityEvent,
  type ActivityPageData,
  type Board,
  type Decision,
  type Overview,
  type PlanExecutionComparison,
  type Step,
  type Task,
  type TaskBrief,
  type TaskDetail,
} from "./model";

export interface DecisionInput {
  option_key: string;
  note?: string | undefined;
  approver_id: string;
  device_id: string;
  idempotency_key: string;
}

export type DecisionOutcome = "approved" | "deferred" | "resolved";

export interface WorkspacePickupStatus {
  pollState: "pending" | "healthy" | "idle" | "problem" | null;
  lastPollAt: string | null;
  lastEmptyPollAt: string | null;
  lastSuccessAt: string | null;
  lastFailureReason: string | null;
}

// @effect-diagnostics-next-line extendsNativeError:off - React consumes this at a Promise boundary.
export class RequestError extends Error {
  constructor(readonly status: number) {
    super("请求未完成");
  }
}

export function createApi(fetch: AutoLoopFetch) {
  async function request(path: string, init?: RequestInit): Promise<unknown> {
    const response = await fetch(path, init);
    if (!response.ok) {
      if (
        path.endsWith("/graph") ||
        path.endsWith("/graph-analysis") ||
        path.endsWith("/graph/apply-proposal") ||
        /^\/projects\/[^/]+\/graph\/proposals\//.test(path) ||
        path.startsWith("/intake")
      ) {
        const problem = await response.json().catch(() => ({}));
        if (typeof problem.error === "string") throw new Error(problem.error);
      }
      throw new RequestError(response.status);
    }
    return response.json();
  }
  return apiMethods(request);
}

export const AutoLoopContext = createContext<{
  apiRoot: string;
  environmentId: EnvironmentId;
  sourceThreadId?: ThreadId | undefined;
  api: ReturnType<typeof createApi>;
  fetch: AutoLoopFetch;
} | null>(null);

export function useAutoLoop() {
  const binding = useContext(AutoLoopContext);
  if (!binding) throw new Error("AutoLoop requires an environment");
  return binding;
}

export const activityStorageKey = (root: string, name: string) =>
  `autoloop-activity:${root}:${name}`;

function record(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new RequestError(0);
  return value as Record<string, unknown>;
}

function list(value: unknown): unknown[] {
  if (!Array.isArray(value)) throw new RequestError(0);
  return value;
}

function string(value: unknown): string {
  if (typeof value !== "string") throw new RequestError(0);
  return value;
}

function number(value: unknown): number {
  if (!Number.isSafeInteger(value) || (value as number) < 0) throw new RequestError(0);
  return value as number;
}

function countOrUnknown(value: unknown) {
  return value === null || value === -1 ? null : number(value);
}

function stringMap(value: unknown) {
  const row = record(value);
  return Object.fromEntries(
    Object.entries(row).filter((entry): entry is [string, string] => typeof entry[1] === "string"),
  );
}

function taskBrief(value: unknown): TaskBrief | undefined {
  if (!value || typeof value !== "object" || Array.isArray(value)) return undefined;
  const row = record(value);
  const brief: TaskBrief = {};
  for (const field of [...taskBriefFields, "current_status_plain"] as const) {
    const content = plainTaskText(row[field]);
    if (content) brief[field] = content;
  }
  return taskBriefFields.some((field) => brief[field]) ? brief : undefined;
}

function text(value: unknown, ...privateIds: string[]) {
  const content = businessText(string(value));
  const tokens = content.toLowerCase().split(/[^a-z0-9_-]+/);
  return privateIds.some(
    (id) => id && (content === id || (id.length >= 4 && tokens.includes(id.toLowerCase()))),
  )
    ? ""
    : content;
}

function decision(item: unknown): Decision {
  const row = record(item);
  const gate = string(row.gate_id);
  const slug = string(row.project_slug);
  const task = string(row.task_key);
  const keys = [gate, slug, task];
  return {
    gate_id: gate,
    project_slug: slug,
    task_key: task,
    project_name: text(row.project_name, gate, task),
    task_title: text(row.task_title, ...keys),
    summary: text(row.summary, ...keys),
    why_now: text(row.why_now, ...keys),
    waiting_minutes: countOrUnknown(row.waiting_minutes),
    reminder_count: number(row.reminder_count),
    options: list(row.options).map((item) => {
      const option = record(item);
      if (typeof option.recommended !== "boolean") throw new RequestError(0);
      const key = string(option.key);
      const label =
        row.business_choice === true
          ? text(option.label, ...keys)
          : text(option.label, key, ...keys);
      return { key, label, recommended: option.recommended };
    }),
  };
}

function taskCard(item: unknown, slug: string): Task {
  const task = record(item);
  const key = string(task.task_key);
  const reference = task.linear_identifier;
  const linearIdentifier =
    typeof reference === "string" && /^[A-Z][A-Z0-9]*-[1-9][0-9]*$/.test(reference)
      ? reference
      : undefined;
  return {
    task_key: key,
    title: linearIdentifier ? string(task.title) : text(task.title, key, slug),
    linear_identifier: linearIdentifier,
    task_number:
      typeof task.task_number === "string" && /^[A-Z][A-Z0-9]{1,19}-\d{3,8}$/.test(task.task_number)
        ? task.task_number
        : undefined,
    status_label: text(task.status_label, key, slug),
    priority: text(task.priority, key, slug),
    updated_label:
      task.updated_label === null || task.updated_label === "时间未知"
        ? ""
        : text(task.updated_label, key, slug),
  };
}

function activityStep(row: Record<string, unknown>, ...keys: string[]): Step {
  const type = string(row.type);
  const date = string(row.occurred_at);
  if (!Object.hasOwn(eventTones, type) || !Number.isFinite(Date.parse(date)))
    throw new RequestError(0);
  return { type: type as Step["type"], title: text(row.title, ...keys), occurred_at: date };
}

function activityEvent(item: unknown): ActivityEvent {
  const row = record(item);
  const id = string(row.event_id);
  const project = string(row.project_slug);
  const task = string(row.task_key);
  const keys = [id, project, task];
  const urgency = row.urgency;
  if ((urgency !== "urgent" && urgency !== "normal") || typeof row.notify_eligible !== "boolean") {
    throw new RequestError(0);
  }
  return {
    ...activityStep(row, ...keys),
    event_id: id,
    project_slug: project,
    task_key: task,
    project_name: text(row.project_name, id, task),
    task_title: text(row.task_title, ...keys),
    summary: row.summary == null ? "" : text(row.summary, ...keys),
    urgency,
    notify_eligible: row.notify_eligible,
  };
}

function decodeGraph(input: unknown): TaskGraph {
  const graph = record(input);
  return {
    revision: string(graph.revision),
    nodes: Object.fromEntries(
      Object.entries(record(graph.nodes)).map(([key, value]) => {
        const node = record(value);
        return [
          key,
          {
            focus:
              typeof node.focus === "string" && Object.hasOwn(taskFocus, node.focus)
                ? (node.focus as TaskFocus)
                : "implementation",
            state: string(node.state),
            ...(node.lane === "run_queue" ||
            node.lane === "external_wait" ||
            node.lane === "roadmap"
              ? { lane: node.lane }
              : {}),
            parent: typeof node.parent === "string" ? node.parent : null,
            editable: node.editable === true,
            optional: node.optional === true,
            ...(typeof node.group === "string" && node.group.trim()
              ? { group: node.group.trim() }
              : {}),
            scope: list(node.scope).map(string),
            artifact: text(node.artifact),
            architecture: text(node.architecture),
          },
        ];
      }),
    ),
    links: list(graph.links).map((value) => {
      const edge = record(value);
      return {
        from: string(edge.from),
        to: string(edge.to),
        kind: string(edge.kind),
        reason: text(edge.reason),
        input: edge.input === "delivery" || edge.input === "behavior" ? edge.input : undefined,
        ...(edge.decision === "satisfied" ||
        edge.decision === "upstream_incomplete" ||
        edge.decision === "target_unavailable" ||
        edge.decision === "behavior_unverified"
          ? { decision: edge.decision }
          : {}),
      };
    }),
  };
}

function decodePlanExecution(input: unknown): PlanExecutionComparison {
  const comparison = record(input);
  return {
    version: number(comparison.version),
    plan_task_key: string(comparison.plan_task_key),
    selected: string(comparison.selected),
    nodes: Object.fromEntries(
      Object.entries(record(comparison.nodes)).map(([key, value]) => {
        const node = record(value);
        return [
          key,
          {
            task_key: string(node.task_key),
            title: text(node.title),
            runs: list(node.runs).map((item) => ({ run: string(record(item).run) })),
            waits:
              node.waits === null
                ? null
                : list(node.waits).map((item) => {
                    const wait = record(item);
                    return {
                      receipt: string(wait.receipt),
                      reason: string(wait.reason),
                      at: string(wait.at),
                    };
                  }),
            reworks: node.reworks === null ? null : number(node.reworks),
            candidate_replacements: list(node.candidate_replacements).map((item) => {
              const replacement = record(item);
              return {
                failed_check: string(replacement.failed_check),
                passing_check: string(replacement.passing_check),
              };
            }),
          },
        ];
      }),
    ),
    pairs: list(comparison.pairs).map((value) => {
      const pair = record(value);
      const [left, right] = list(pair.nodes);
      return {
        nodes: [string(left), string(right)],
        planned_parallel: typeof pair.planned_parallel === "boolean" ? pair.planned_parallel : null,
        plan_reasons: list(pair.plan_reasons).map(string),
        paths: list(pair.paths).map((item) => {
          const [a, b] = list(item);
          return [string(a), string(b)];
        }),
        actual_overlap: typeof pair.actual_overlap === "boolean" ? pair.actual_overlap : null,
      };
    }),
  };
}

function decodeAnalysis(input: unknown): GraphAnalysis {
  const row = record(input);
  return {
    key: string(row.key),
    revision: string(row.revision),
    status: string(row.status),
    thread: row.thread == null ? "" : string(row.thread),
    report: string(row.report),
    preview_href: typeof row.preview_href === "string" ? row.preview_href : undefined,
    proposal_actions: (Array.isArray(row.proposal_actions) ? row.proposal_actions : []).map(
      (value, index) => {
        const action = record(value);
        const fields = stringMap(action);
        return {
          ...fields,
          index,
          op: fields.op ?? "",
          ...(action.lane === "run_queue" ||
          action.lane === "external_wait" ||
          action.lane === "roadmap"
            ? { lane: action.lane }
            : {}),
          applicable: action.applicable === true,
          write_scope: Array.isArray(action.write_scope) ? action.write_scope.map(string) : [],
        };
      },
    ),
  };
}

const copilotFields = ["title", "description", "acceptance", "dependencies"] as const;

export type TaskCopilotChange = {
  field: (typeof copilotFields)[number];
  before: string;
  after: string;
};

export interface TaskCopilotNote {
  id: string;
  kind: "note" | "question" | "answer" | "proposal";
  content: string;
  pinned: boolean;
  created_at: string;
  proposal?: { status: "pending" | "applied"; changes: TaskCopilotChange[] };
}

function copilotNote(value: unknown): TaskCopilotNote {
  const note = record(value);
  const { kind, pinned } = note;
  const created_at = string(note.created_at);
  if (
    (kind !== "note" && kind !== "question" && kind !== "answer" && kind !== "proposal") ||
    typeof pinned !== "boolean" ||
    !Number.isFinite(Date.parse(created_at))
  ) {
    throw new RequestError(0);
  }
  const result: TaskCopilotNote = {
    id: string(note.id),
    kind,
    content: string(note.content),
    pinned,
    created_at,
  };
  if (kind === "proposal") {
    const { before, after } = record(note.proposed_patch);
    const original = record(before);
    const revised = record(after);
    const status = note.patch_status;
    const fields = copilotFields.filter((field) => Object.hasOwn(revised, field));
    if (
      (status !== "pending" && status !== "applied") ||
      fields.length === 0 ||
      fields.length !== Object.keys(revised).length ||
      fields.length !== Object.keys(original).length ||
      fields.some((field) => !Object.hasOwn(original, field))
    ) {
      throw new RequestError(0);
    }
    function display(value: unknown) {
      return typeof value === "string" ? value : JSON.stringify(value, null, 2);
    }
    result.proposal = {
      status,
      changes: fields.map((field) => ({
        field,
        before: display(original[field]),
        after: display(revised[field]),
      })),
    };
  }
  return result;
}

type CopilotAction =
  | {
      operation: "notes";
      input: { content: string; pinned: boolean } | { note_id: string; pinned: boolean };
    }
  | { operation: "ask"; input: { question: string } }
  | { operation: "propose-edit"; input: { instruction: string } };

function copilotPath(key: string, operation: CopilotAction["operation"] | "apply-proposal") {
  return `/tasks/${encodeURIComponent(key)}/${operation}`;
}

function worktreePath(slug: string) {
  return `/projects/${encodeURIComponent(slug)}/worktrees`;
}

function worktreeArchive(value: unknown) {
  const item = record(value);
  return { path: string(item.source_path), manifest: string(item.manifest_path) };
}

function pickupTimestamp(value: unknown): string | null {
  return typeof value === "string" && Number.isFinite(Date.parse(value)) ? value : null;
}

function worktreePlan(data: Record<string, unknown>) {
  return {
    candidates: list(data.candidates).map((value) => {
      const item = record(value);
      return {
        path: string(item.path),
        branch: item.branch == null ? undefined : string(item.branch),
        detail: string(item.detail),
        action: string(item.action),
      };
    }),
  };
}

function apiMethods(request: (path: string, init?: RequestInit) => Promise<unknown>) {
  async function worktreeRequest(path: string, init: RequestInit) {
    try {
      return record(await request(path, init));
    } catch (error) {
      if (error instanceof RequestError && [404, 405, 501].includes(error.status)) return null;
      throw error;
    }
  }

  async function worktreeGc(slug: string, action: "preview" | "apply", signal?: AbortSignal) {
    const data = await worktreeRequest(`${worktreePath(slug)}/gc`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action }),
      ...(signal ? { signal } : {}),
    });
    if (data && data.dry_run !== (action === "preview")) throw new RequestError(0);
    return data;
  }

  return {
    async worktreeHealth(slug: string, signal: AbortSignal, includePlan = false) {
      const preview = includePlan ? await worktreeGc(slug, "preview", signal) : null;
      const data = preview ?? (await worktreeRequest(worktreePath(slug), { signal }));
      if (!data) return null;
      return {
        activeCount: number(data.active_count),
        pendingCount: number(preview ? preview.candidate_count : data.pending_gc_count),
        archivedCount: number(data.archived_count),
        archiveTtlDays: number(data.archive_ttl_days),
        archived: list(data.archived).map(worktreeArchive),
        plan: preview ? worktreePlan(preview) : null,
      };
    },

    async previewWorktreeCleanup(slug: string) {
      const data = await worktreeGc(slug, "preview");
      return data ? worktreePlan(data) : null;
    },

    async applyWorktreeCleanup(slug: string) {
      const data = await worktreeGc(slug, "apply");
      if (!data) return null;
      return {
        removed: number(data.removed_count),
        prunedMetadata: number(data.pruned_metadata_count),
        archivedNow: list(data.archived_now).map(worktreeArchive),
      };
    },

    async workspacePickupStatus(signal: AbortSignal): Promise<WorkspacePickupStatus> {
      const data = record(await request("/workspace/pickup-status", { signal }));
      const state = data.pollState;
      return {
        pollState:
          state === "pending" || state === "healthy" || state === "idle" || state === "problem"
            ? state
            : null,
        lastPollAt: pickupTimestamp(data.lastPollAt),
        lastEmptyPollAt: pickupTimestamp(data.lastEmptyPollAt),
        lastSuccessAt: pickupTimestamp(data.lastSuccessAt),
        lastFailureReason:
          typeof data.lastFailureReason === "string" ? data.lastFailureReason : null,
      };
    },

    async overview(signal: AbortSignal, cohort = 1): Promise<Overview> {
      const path = cohort === 1 ? "/overview" : `/overview?delivery_cohort=${cohort}`;
      const data = record(await request(path, { signal }));
      const summary = record(data.summary);
      const score = data.delivery_score ? record(data.delivery_score) : undefined;
      const target = typeof score?.target === "number" ? number(score.target) : undefined;
      if (cohort > 1 && (score?.cohort !== cohort || !target)) throw new RequestError(0);
      return {
        generated_at: string(data.generated_at),
        delivery_score: score && {
          total: number(score.total),
          first_on_time: number(score.first_on_time),
          delivered: number(score.delivered),
          pending: number(score.pending),
          over_budget: number(score.over_budget),
          target,
          cohort: score.cohort === undefined ? undefined : number(score.cohort),
        },
        summary: {
          active_projects: number(summary.active_projects),
          running_tasks: number(summary.running_tasks),
          in_review_tasks: number(summary.in_review_tasks),
          pending_decisions: number(summary.pending_decisions),
          done_today: countOrUnknown(summary.done_today),
          ...(summary.done_today_verified === undefined
            ? {}
            : { done_today_verified: countOrUnknown(summary.done_today_verified) ?? 0 }),
        },
        projects: list(data.projects).map((item) => {
          const project = record(item);
          const health = project.health;
          if (health !== "healthy" && health !== "attention" && health !== "paused")
            throw new RequestError(0);
          const slug = string(project.slug);
          return {
            slug,
            name: text(project.name),
            health,
            running: number(project.running),
            in_review: number(project.in_review),
            pending_decisions: number(project.pending_decisions),
            pending_tasks:
              project.pending_tasks === undefined ? undefined : number(project.pending_tasks),
            done: countOrUnknown(project.done),
          };
        }),
      };
    },

    async inbox(signal: AbortSignal): Promise<Decision[]> {
      const data = record(await request("/inbox", { signal }));
      return list(data.items).map(decision);
    },

    async board(slug: string, signal: AbortSignal): Promise<Board> {
      const data = record(
        await request("/projects/" + encodeURIComponent(slug) + "/board", { signal }),
      );
      const project = record(data.project);
      if (project.slug !== slug) throw new RequestError(0);
      const columns = list(data.columns).map((item): Board["columns"][number] => {
        const col = record(item);
        const key = col.key;
        if (
          key !== "waiting_human" &&
          key !== "in_progress" &&
          key !== "in_review" &&
          key !== "ready" &&
          key !== "done"
        ) {
          throw new RequestError(0);
        }
        return {
          key,
          label: string(col.label),
          tasks: list(col.tasks).map((item) => taskCard(item, slug)),
        };
      });
      if (
        columns.length !== columnKeys.length ||
        new Set(columns.map((column) => column.key)).size !== columnKeys.length
      ) {
        throw new RequestError(0);
      }
      return {
        project: { slug, name: text(project.name) },
        columns,
        ...(data.graph === undefined ? {} : { graph: decodeGraph(data.graph) }),
        ...(data.analyses === undefined
          ? {}
          : { analyses: list(data.analyses).map(decodeAnalysis) }),
      };
    },

    async editGraph(slug: string, revision: string, key: string, changes: GraphChange[]) {
      return decodeGraph(
        await request("/projects/" + encodeURIComponent(slug) + "/graph", {
          body: JSON.stringify({ revision, key, changes }),
          method: "POST",
          headers: { "Content-Type": "application/json" },
        }),
      );
    },

    async analyzeGraph(
      slug: string,
      revision: string,
      key: string,
      task: string | null,
      goal: string,
    ) {
      return record(
        await request("/projects/" + encodeURIComponent(slug) + "/graph-analysis", {
          body: JSON.stringify({ revision, key, task, ...(goal && { goal }) }),
          method: "POST",
          headers: { "Content-Type": "application/json" },
        }),
      );
    },

    async boardProposal(slug: string, proposalKey: string, signal: AbortSignal) {
      return decodeAnalysis(
        await request(
          `/projects/${encodeURIComponent(slug)}/graph/proposals/${encodeURIComponent(proposalKey)}`,
          { signal },
        ),
      );
    },

    async applyGraphProposal(
      slug: string,
      revision: string,
      key: string,
      reference: { analysis_key: string } | { proposal_key: string },
      selectedIndices: number[],
    ) {
      return record(
        await request("/projects/" + encodeURIComponent(slug) + "/graph/apply-proposal", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            revision,
            key,
            ...reference,
            selected_indices: selectedIndices,
          }),
        }),
      );
    },

    async compileIntake(
      project: string,
      rawRequest: string,
      clarification: string,
    ): Promise<CompiledSpec> {
      const data = record(
        await request("/intake/compile", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            project,
            raw_request: rawRequest,
            ...(clarification && { clarification }),
          }),
        }),
      );
      const spec = record(data.spec);
      return {
        baseline: string(data.baseline),
        confirmation_summary: string(data.confirmation_summary),
        write_scope: list(data.write_scope).map(string),
        spec: {
          goal_and_requirements: string(spec.goal_and_requirements),
          prohibitions: string(spec.prohibitions),
          write_boundaries: string(spec.write_boundaries),
          acceptance: string(spec.acceptance),
          dependencies_and_context: string(spec.dependencies_and_context),
        },
      };
    },

    async stageIntake(input: {
      key: string;
      project: string;
      original_request: string;
      form: {
        environment: string;
        entry: string;
        example: string;
        acceptance: string;
        result: string;
        preserve: string;
        clarification: string;
        architecture: string;
        write_scope: string[];
        parallel: false;
      };
    }): Promise<GraphDraft> {
      return (await request("/intake", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(input),
      })) as GraphDraft;
    },

    async confirmIntake(draftKey: string, version: number, key: string): Promise<GraphDraft> {
      return (await request("/intake/" + encodeURIComponent(draftKey) + "/confirm", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ key, version }),
      })) as GraphDraft;
    },

    async graphDraft(key: string, signal: AbortSignal): Promise<GraphDraft> {
      return (await request("/intake/" + encodeURIComponent(key), { signal })) as GraphDraft;
    },

    async activity(
      slug: string,
      page: { before?: string; after?: string },
      signal: AbortSignal,
    ): Promise<ActivityPageData> {
      const query = new URLSearchParams();
      if (slug) query.set("project_slug", slug);
      if (page.before) query.set("before", page.before);
      if (page.after) query.set("after", page.after);
      const data = record(await request("/activity?" + query, { signal }));
      const events = list(data.events).map(activityEvent);
      if (
        typeof data.has_more !== "boolean" ||
        (slug && events.some((event) => event.project_slug !== slug))
      ) {
        throw new RequestError(0);
      }
      return {
        events,
        next_before: data.next_before === null ? null : string(data.next_before),
        next_after: data.next_after === null ? null : string(data.next_after),
        has_more: data.has_more,
      };
    },

    async task(
      slug: string,
      key: string,
      signal?: AbortSignal,
      { readIntegration = false } = {},
    ): Promise<TaskDetail> {
      const path = `/tasks/${encodeURIComponent(key)}${readIntegration ? "?integration=1" : ""}`;
      const data = record(await request(path, signal && { signal }));
      const project = record(data.project);
      const task = taskCard(data.task, slug);
      const recent = list(data.recent_events).map(activityEvent);
      const pending = list(data.pending_decisions).map(decision);
      if (
        project.slug !== slug ||
        task.task_key !== key ||
        [...recent, ...pending].some((item) => item.project_slug !== slug || item.task_key !== key)
      ) {
        throw new RequestError(0);
      }
      const execution = data.execution == null ? undefined : record(data.execution);
      const finalMessage = execution?.message;
      const output =
        finalMessage && typeof finalMessage === "object" && "preview" in finalMessage
          ? finalMessage.preview
          : undefined;
      const timing = data.delivery ? record(data.delivery) : undefined;
      const delivery =
        timing && typeof timing.elapsed_seconds === "number" && typeof timing.reworks === "number"
          ? {
              elapsed_seconds: timing.elapsed_seconds,
              reworks: timing.reworks,
              over_budget: timing.over_budget === true,
            }
          : undefined;
      const recovery = data.recovery_analysis ? record(data.recovery_analysis) : undefined;
      const contract = data.delivery_contract ? record(data.delivery_contract) : undefined;
      const outcome = execution?.outcome ? record(execution.outcome) : undefined;
      const integration =
        execution?.integration_readback == null
          ? undefined
          : record(execution.integration_readback);
      const branch = typeof integration?.branch === "string" ? integration.branch : null;
      const candidate = typeof integration?.candidate === "string" ? integration.candidate : null;
      const branchHead =
        typeof integration?.branch_head === "string" ? integration.branch_head : null;
      const spec = data.technical_spec == null ? undefined : record(data.technical_spec);
      return {
        project: { slug, name: text(project.name, key) },
        human_brief: taskBrief(data.human_brief),
        technical_spec: spec && {
          description: typeof spec.description === "string" ? spec.description : undefined,
          planned_description:
            typeof spec.planned_description === "string" ? spec.planned_description : undefined,
          write_scope: spec.write_scope,
          prerequisites: spec.prerequisites,
          acceptance: spec.acceptance,
        },
        recovery_analysis: recovery && {
          key: string(recovery.key),
          state: string(recovery.state),
          reason: string(recovery.reason),
        },
        delivery_contract: contract && {
          intent: string(contract.intent),
          environment: string(contract.environment),
          profile: string(contract.profile),
        },
        task,
        execution_history: list(data.execution_history ?? []).map((entry) => {
          const row = record(entry);
          return {
            thread: typeof row.thread === "string" ? row.thread : undefined,
            agent: string(row.agent),
            status: string(row.status),
            reason: string(row.reason),
          };
        }),
        execution: execution && {
          status: string(execution.status),
          scope: typeof execution.scope === "string" ? execution.scope : "",
          provider: typeof execution.provider === "string" ? execution.provider : "",
          model: typeof execution.model === "string" ? execution.model : "",
          effort: typeof execution.effort === "string" ? execution.effort : "",
          head: typeof execution.head === "string" ? execution.head : undefined,
          integration:
            typeof execution.integration === "string" ? execution.integration : undefined,
          evidence: typeof execution.evidence === "string" ? execution.evidence : undefined,
          receipt: typeof execution.receipt === "string" ? execution.receipt : undefined,
          integration_readback: integration && {
            branch,
            candidate,
            branch_head: branchHead,
            contains_candidate:
              branch &&
              candidate &&
              branchHead &&
              typeof integration.contains_candidate === "boolean"
                ? integration.contains_candidate
                : null,
          },
          worktree: typeof execution.worktree === "string" ? execution.worktree : undefined,
          next_action:
            typeof execution.next_action === "string" ? execution.next_action : undefined,
          phase: typeof execution.phase === "string" ? execution.phase : undefined,
          outcome: outcome && {
            status: string(outcome.status),
            profile: string(outcome.profile),
            scenarios: list(outcome.scenarios).map((value) => {
              const item = record(value);
              return {
                id: string(item.id),
                status: string(item.status),
                actual: text(item.actual),
              };
            }),
          },
          can_recheck:
            !["repair", "plan", "report", "resume"].includes(String(execution.next_action)) &&
            (execution.status === "review" || execution.status === "failed") &&
            ((typeof execution.head === "string" && typeof execution.evidence === "string") ||
              (Array.isArray(execution.observations) &&
                execution.observations.some((o) => o?.passed === false))),
          output: typeof output === "string" ? output : undefined,
          issue: typeof execution.issue === "string" ? execution.issue : undefined,
          thread_id: typeof execution.thread_id === "string" ? execution.thread_id : undefined,
          run_id: typeof execution.run_id === "string" ? execution.run_id : undefined,
          run_status: typeof execution.run_status === "string" ? execution.run_status : undefined,
        },
        delivery,
        ...(data.plan_execution
          ? { plan_execution: decodePlanExecution(data.plan_execution) }
          : {}),
        state: typeof data.state === "string" ? data.state : undefined,
        editable_states: list(data.editable_states ?? []).map(string),
        requirement: data.requirement === undefined ? undefined : stringMap(data.requirement),
        version: data.version === undefined ? undefined : number(data.version),
        spec_version: data.spec_version === undefined ? undefined : number(data.spec_version),
        priority_value: data.priority_value === undefined ? undefined : number(data.priority_value),
        can_edit_content: data.can_edit_content === true,
        relations: list(data.relations ?? []).map((item) => {
          const row = record(item);
          return {
            kind: string(row.kind),
            outgoing: row.outgoing === true,
            slug: string(row.slug),
            key: string(row.key),
            label: string(row.label),
          };
        }),
        source_state: typeof data.source_state === "string" ? text(data.source_state) : undefined,
        description: typeof data.description === "string" ? data.description : undefined,
        description_withheld: data.description_withheld === true,
        due_date:
          typeof data.due_date === "string" && /^\d{4}-\d{2}-\d{2}$/.test(data.due_date)
            ? data.due_date
            : undefined,
        waiting_reason:
          typeof data.waiting_reason === "string" ? text(data.waiting_reason, key) : undefined,
        steps: list(data.steps).map((item) => activityStep(record(item), slug, key)),
        recent_events: recent.slice(0, 3),
        pending_decisions: pending,
      };
    },

    async translateTaskBrief(key: string, version: number | undefined) {
      const result = record(
        await request("/tasks/" + encodeURIComponent(key) + "/human-brief", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ version }),
        }),
      );
      return { version: number(result.version), human_brief: taskBrief(result.human_brief) };
    },

    async taskCopilotNotes(key: string, signal: AbortSignal): Promise<TaskCopilotNote[]> {
      const data = record(await request(copilotPath(key, "notes"), { signal }));
      return list(data.notes).map(copilotNote);
    },

    async taskCopilotAction(key: string, { operation, input }: CopilotAction) {
      return copilotNote(
        await request(copilotPath(key, operation), { body: JSON.stringify(input) }),
      );
    },

    async applyTaskCopilotProposal(key: string, proposalId: string) {
      const result = record(
        await request(copilotPath(key, "apply-proposal"), {
          body: JSON.stringify({ proposal_id: proposalId }),
        }),
      );
      if (result.proposal_id !== proposalId || result.patch_status !== "applied") {
        throw new RequestError(0);
      }
      return { version: number(result.version), specDrift: result.spec_drift === true };
    },

    async updateTask(
      key: string,
      version: number,
      changes: {
        title?: string;
        description?: string;
        priority?: number;
        due_date?: string | null;
        state?: string;
      },
    ) {
      const result = record(
        await request("/tasks/" + encodeURIComponent(key) + "/update", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ version, changes }),
        }),
      );
      return { version: number(result.version) };
    },

    async decide(
      gate: string,
      input: DecisionInput,
    ): Promise<{ outcome: DecisionOutcome; replayed: boolean }> {
      const response = record(
        await request("/inbox/" + encodeURIComponent(gate) + "/decide", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(input),
        }),
      );
      const status = response.status;
      if (
        response.gate_id !== gate ||
        typeof response.replayed !== "boolean" ||
        (status !== "approved" && status !== "deferred" && status !== "resolved")
      ) {
        throw new RequestError(0);
      }
      return { outcome: status, replayed: response.replayed };
    },
  };
}

export function savedDecision(gate: string): DecisionInput | null {
  const value = sessionStorage.getItem(attemptKey(gate));
  if (!value) return null;
  try {
    const data = record(JSON.parse(value));
    return {
      option_key: string(data.option_key),
      note: typeof data.note === "string" ? data.note : undefined,
      approver_id: string(data.approver_id),
      device_id: string(data.device_id),
      idempotency_key: string(data.idempotency_key),
    };
  } catch {
    return null;
  }
}

function attemptKey(gate: string) {
  return "autoloop-attempt:" + gate;
}

export function prepareDecision(gate: string, option: string, note: string) {
  const approver = "local-owner";
  const existing = savedDecision(gate);
  if (existing && existing.approver_id !== approver) throw new RequestError(412);
  if (existing) return existing;
  let device = localStorage.getItem("autoloop-device");
  if (!device) {
    device = newRequestId();
    localStorage.setItem("autoloop-device", device);
  }
  const input: DecisionInput = {
    option_key: option,
    ...(note.trim() ? { note: note.trim() } : {}),
    approver_id: approver,
    device_id: device,
    idempotency_key: newRequestId(),
  };
  sessionStorage.setItem(attemptKey(gate), JSON.stringify(input));
  return input;
}

export function forgetDecision(gate: string) {
  sessionStorage.removeItem(attemptKey(gate));
}
