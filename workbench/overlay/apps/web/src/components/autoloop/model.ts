export interface Project {
  slug: string;
  name: string;
  running: number;
  in_review: number;
  pending_decisions: number;
  pending_tasks?: number | undefined;
  done: number | null;
  health: "healthy" | "attention" | "paused";
}

export interface Overview {
  delivery_score?:
    | {
        total: number;
        first_on_time: number;
        delivered: number;
        pending: number;
        over_budget: number;
        target?: number | undefined;
        cohort?: number | undefined;
      }
    | undefined;
  generated_at: string;
  summary: {
    active_projects: number;
    running_tasks: number;
    in_review_tasks: number;
    pending_decisions: number;
    done_today: number | null;
    done_today_verified?: number;
  };
  projects: Project[];
}

export interface Option {
  key: string;
  label: string;
  recommended: boolean;
}

export interface Decision {
  gate_id: string;
  project_slug: string;
  project_name: string;
  task_key: string;
  task_title: string;
  summary: string;
  why_now: string;
  options: Option[];
  waiting_minutes: number | null;
  reminder_count: number;
}

export const columnKeys = ["waiting_human", "in_progress", "in_review", "ready", "done"] as const;
export type ColumnKey = (typeof columnKeys)[number];
export type PickupLane = "run_queue" | "external_wait" | "roadmap";
export const pickupLaneLabels = {
  run_queue: "待发车跑道",
  external_wait: "外部阻塞",
  roadmap: "规划池",
} satisfies Record<PickupLane, string>;

export interface Task {
  task_key: string;
  title: string;
  status_label: string;
  priority: string;
  updated_label: string;
  linear_identifier?: string | undefined;
  task_number?: string | undefined;
}

export interface Board {
  graph?: TaskGraph;
  analyses?: GraphAnalysis[];
  project: Pick<Project, "slug" | "name">;
  columns: { key: ColumnKey; label: string; tasks: Task[] }[];
}

export const eventTones = {
  queued: "info",
  resumed: "info",
  needs_input: "warning",
  claimed: "info",
  started: "info",
  running: "info",
  result: "neutral",
  failed: "danger",
  review_pending: "review",
  merging: "info",
  merged: "success",
  merge_failed: "danger",
  completed: "success",
  waiting_human: "warning",
} as const;

export interface Step {
  type: keyof typeof eventTones;
  title: string;
  occurred_at: string;
}

export interface ActivityEvent extends Step {
  event_id: string;
  project_slug: string;
  project_name: string;
  task_key: string;
  task_title: string;
  summary: string;
  urgency: "urgent" | "normal";
  notify_eligible: boolean;
}

export interface ActivityPageData {
  events: ActivityEvent[];
  next_before: string | null;
  next_after: string | null;
  has_more: boolean;
}

export const taskBriefFields = [
  "summary",
  "user_outcome",
  "scope_plain",
  "human_attention",
] as const;
export type TaskBrief = Partial<
  Record<(typeof taskBriefFields)[number] | "current_status_plain", string>
>;

const technicalBriefText =
  /[`{}<>]|(?:[\w.~-]+)?[/\\][\w.*~-]+|\b[\w]+_[\w_]+\b|\b[\w.-]+\.(?:tsx?|jsx?|py|json|sql|ya?ml|toml|md|sh|go|rs|css|html|vue)\b|\b(?:sha(?:256)?|commit(?: hash)?|sqlite|pytest|ruff|http|schema|ddl|api|worktree)\b|工作树|提交哈希|候选提交|\b[0-9a-f]{7,64}\b/i;

const userSlashCommand = /(?<![\w./~\\-])\/(?:shape|side|btw|clear)(?![\w./~\\-])/g;
const taskSectionLabels = new Set([
  "前置依赖",
  "前置依赖与上下文",
  "背景与现状核对",
  "目标",
  "目标与范围",
  "验收标准",
  "验收条件",
  "要做什么",
  "做完你能看到什么变化",
  "做完看到什么变化",
  "完成结果",
  "影响范围",
  "当前进展",
  "需要你确认",
  "需要人工确认",
  "摘要待生成",
  "本卡的工作内容需要补充白话说明",
  "完成后可以按卡片约定核对结果",
  "影响范围以本卡约定为准",
  "暂无额外的人工确认说明",
]);

export function plainTaskText(value: unknown) {
  const text = typeof value === "string" ? value.trim() : "";
  const normalized = text.normalize("NFKC");
  const label = normalized
    .replace(/[\s:。.!！]+$/u, "")
    .replace(/^(?:【(.+)】|\*\*(.+)\*\*)$/u, "$1$2")
    .trim();
  if (
    !/[\p{L}\p{N}]/u.test(label) ||
    /^\s*#{1,6}(?!#)/m.test(normalized) ||
    /^(?:【[^】]*】|[^:\n]{1,24}:)$/u.test(normalized) ||
    taskSectionLabels.has(label) ||
    technicalBriefText.test(normalized.replace(userSlashCommand, ""))
  ) {
    return "";
  }
  return text;
}

export function plainTaskTitle(title: string) {
  return plainTaskText(title.replace(/^(?:\[[A-Z][A-Z0-9]*-\d+\]\s*)+/, "")).replaceAll(
    "SaaS 托管",
    "平台托管",
  );
}

export interface TaskDetail {
  human_brief?: TaskBrief | undefined;
  technical_spec?:
    | {
        description?: string | undefined;
        planned_description?: string | undefined;
        write_scope?: unknown;
        prerequisites?: unknown;
        acceptance?: unknown;
      }
    | undefined;
  recovery_analysis?: { key: string; state: string; reason: string } | undefined;
  delivery_contract?: { intent: string; environment: string; profile: string } | undefined;
  execution_history?: {
    thread?: string | undefined;
    agent: string;
    status: string;
    reason: string;
  }[];
  execution?:
    | {
        status: string;
        scope: string;
        provider: string;
        model: string;
        effort: string;
        head?: string | undefined;
        integration?: string | undefined;
        evidence?: string | undefined;
        receipt?: string | undefined;
        integration_readback?: {
          branch: string | null;
          candidate: string | null;
          branch_head: string | null;
          contains_candidate: boolean | null;
        } | undefined;
        worktree?: string | undefined;
        issue?: string | undefined;
        can_recheck?: boolean | undefined;
        next_action?: string | undefined;
        phase?: string | undefined;
        outcome?:
          | {
              status: string;
              profile: string;
              scenarios: { id: string; status: string; actual: string }[];
            }
          | undefined;
        output?: string | undefined;
        thread_id?: string | undefined;
        run_id?: string | undefined;
        run_status?: string | undefined;
      }
    | undefined;
  state?: string | undefined;
  editable_states?: string[] | undefined;
  requirement?: Record<string, string> | undefined;
  description?: string | undefined;
  description_withheld?: boolean | undefined;
  due_date?: string | undefined;
  version?: number | undefined;
  spec_version?: number | undefined;
  priority_value?: number | undefined;
  can_edit_content?: boolean;
  source_state?: string | undefined;
  relations?: { kind: string; outgoing: boolean; slug: string; key: string; label: string }[];
  waiting_reason?: string | undefined;
  delivery?: { elapsed_seconds: number; reworks: number; over_budget: boolean } | undefined;
  plan_execution?: PlanExecutionComparison;
  project: Board["project"];
  task: Task;
  steps: Step[];
  recent_events: ActivityEvent[];
  pending_decisions: Decision[];
}

export interface PlanExecutionComparison {
  version: number;
  plan_task_key: string;
  selected: string;
  nodes: Record<
    string,
    {
      task_key: string;
      title: string;
      runs: { run: string }[];
      waits: { receipt: string; reason: string; at: string }[] | null;
      reworks: number | null;
      candidate_replacements: { failed_check: string; passing_check: string }[];
    }
  >;
  pairs: {
    nodes: [string, string];
    planned_parallel: boolean | null;
    plan_reasons: string[];
    paths: [string, string][];
    actual_overlap: boolean | null;
  }[];
}

export const columns = {
  waiting_human: { label: "待我拍板", tone: "warning" },
  in_progress: { label: "进行中", tone: "info" },
  in_review: { label: "待验收", tone: "review" },
  ready: { label: "待启动", tone: "neutral" },
  done: { label: "已完成", tone: "success" },
} satisfies Record<ColumnKey, { label: string; tone: string }>;

export const health = {
  healthy: { label: "运行中", tone: "success" },
  attention: { label: "需关注", tone: "warning" },
  paused: { label: "已暂停", tone: "neutral" },
};

export const count = new Intl.NumberFormat("zh-CN").format;

export function waiting(minutes: number | null) {
  if (minutes === null || minutes < 0) return "";
  if (minutes < 1) return "刚刚";
  if (minutes < 60) return `${minutes} 分钟`;
  if (minutes < 1440) {
    const remainder = minutes % 60;
    return `${Math.floor(minutes / 60)} 小时${remainder ? ` ${remainder} 分` : ""}`;
  }
  return `${Math.floor(minutes / 1440)} 天`;
}

// Omit accidental operational metadata in text values. Identifiers used for joins stay private.
const operationalText =
  /fencing_epoch|write_scope_json|stable_key|稳定键|来源（文件\/表\/行）|rowid|spec_version|\b(?:CAS|Refinery|runner|N\/A|TBD|null|undefined)\b|未关联|--|\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b|\b[0-9a-f]{8,}\b|(?<!提交 )\b[0-9a-f]{7}\b|\b[A-Z]{2,}-\d+\b/i;
export function businessText(value: string | null, replacement = "") {
  const text = typeof value === "string" ? value.trim() : "";
  return text && !operationalText.test(text) ? text : replacement;
}

export const taskFocus = {
  interface: "界面",
  implementation: "实现",
  unit: "单元测试",
  live: "真实测试",
  docs: "文档",
  decision: "拍板",
} as const;

export type TaskFocus = keyof typeof taskFocus;

export interface GraphNode {
  group?: string | null | undefined;
  lane?: PickupLane;
  optional?: boolean;
  focus: TaskFocus;
  state: string;
  parent: string | null;
  editable: boolean;
  scope: string[];
  artifact: string;
  architecture: string;
}

export interface GraphEdge {
  from: string;
  to: string;
  kind: string;
  reason: string;
  input?: "delivery" | "behavior" | undefined;
  decision?: "satisfied" | "upstream_incomplete" | "target_unavailable" | "behavior_unverified";
}

type PlanWait = "write_scope" | "project_capacity" | "serial_group";

export interface PlanExecutionPreview {
  conditional_on_external_inputs?: boolean;
  project_limit: number;
  occupied: number;
  topological_ready: string[];
  topological_pairs: { nodes: [string, string]; paths: [string, string][]; waits: PlanWait[] }[];
  first_wave: string[];
  queued: Record<
    string,
    { waits: PlanWait[]; overlaps: { node: string; paths: [string, string][] }[] }
  >;
  predecessors: Record<string, string[]>;
}

export interface TaskGraph {
  revision: string;
  nodes: Record<string, GraphNode>;
  links: GraphEdge[];
  // Optional server statistics may describe a different set of tasks than the current filter.
  groups?: unknown;
}

export type GraphChange =
  | { op: "optional"; to: string; value: boolean }
  | { op: "add"; from: string; to: string; reason: string; input?: "delivery" | "behavior" }
  | { op: "remove"; from: string; to: string }
  | { op: "focus"; to: string; focus: TaskFocus };

export const graphProposalGroups = [
  { label: "拟归档", operations: ["archive_task"] },
  { label: "拟重开", operations: ["reopen_task"] },
  { label: "拟新建", operations: ["create_task"] },
  { label: "拟调整分流", operations: ["set_lane"] },
  { label: "拟改连线", operations: ["add_edge", "remove_edge"] },
  { label: "拟归组", operations: ["set_group"] },
] as const;

export interface GraphProposalAction {
  index: number;
  op: string;
  applicable: boolean;
  blocked_reason?: string | undefined;
  task?: string | undefined;
  task_number?: string | undefined;
  title?: string | undefined;
  from?: string | undefined;
  to?: string | undefined;
  group?: string | undefined;
  reason?: string | undefined;
  description?: string | undefined;
  target_state?: string | undefined;
  lane?: PickupLane;
  write_scope: string[];
}

const compiledSpecSections = {
  goal_and_requirements: "核心目标与硬规格",
  prohibitions: "严禁事项 / 负向边界",
  write_boundaries: "严格写范围白名单",
  acceptance: "可客观核验的验收清单",
  dependencies_and_context: "前置依赖与上下文",
} as const;

export interface CompiledSpec {
  baseline: string;
  confirmation_summary: string;
  spec: Record<keyof typeof compiledSpecSections, string>;
  write_scope: string[];
}

export interface GraphAnalysis {
  key: string;
  revision: string;
  status: string;
  thread: string;
  report: string;
  preview_href?: string | undefined;
  proposal_actions?: GraphProposalAction[];
}

export interface GraphDraft {
  project: { slug: string };
  version: number;
  current_version: number;
  receipt: { task_key: string } | null;
  plan: {
    title: string;
    architecture: string;
    issues: string[];
    warnings?: string[];
    execution_preview?: PlanExecutionPreview | null;
    can_confirm: boolean;
    steps: {
      key: string;
      title: string;
      focus: TaskFocus;
      output: string;
      paths: string[];
      checks: { id: string; expected: string | boolean | number }[];
      after: { from: string; reason: string }[];
    }[];
  };
}
