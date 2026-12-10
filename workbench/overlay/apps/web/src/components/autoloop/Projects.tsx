import { useEffect, useState, type ReactNode } from "react";
import { Link } from "@tanstack/react-router";
import { ThreadId } from "@t3tools/contracts";
import { DesktopDelivery } from "./DesktopDelivery";
import { Dialog as DialogPrimitive } from "@base-ui/react/dialog";
import { DependencyGraph } from "./DependencyGraph";
import { ProjectRequirementChatButton, TaskCopilotPanel } from "./TaskCopilotPanel";
import { TaskArchiveButton, TaskEditor } from "./TaskEditor";
import { LiveControls } from "./steering/LiveControls";
import { StartControl } from "./StartControl";
import { ArrowUpRight, ChevronDown, ChevronLeft, X } from "lucide-react";
import { Button } from "../ui/button";
import {
  Dialog,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogPopup,
  DialogTitle,
} from "../ui/dialog";
import { Popover, PopoverPopup, PopoverTrigger } from "../ui/popover";
import { toastManager } from "../ui/toast";
import { BoardColumnHeading, TaskPriority, TaskStatus } from "./TaskBadges";
import { RequestError, useAutoLoop } from "./api";
import { ProjectManagement, useRegisteredProjects } from "./ProjectManagement";
import { newRequestId } from "./requestId";
import { autoLoopJson } from "./transport";
import type { DecisionActions } from "./decisions";
import { demoBoard, type Event } from "./demo";
import { DecisionCard } from "./Inbox";
import {
  businessText,
  columns,
  count,
  pickupLaneLabels,
  plainTaskTitle,
  waiting,
  type Board,
  type ColumnKey,
  type Decision,
  type GraphNode,
  type Overview,
  type PlanExecutionComparison,
  type Project,
  type Task,
  type TaskDetail,
} from "./model";
import { Dot, Empty, Skeleton } from "./ui";

export const boardHref = (slug: string) => "#/projects/" + encodeURIComponent(slug);
export const taskHref = (slug: string, task: string) =>
  boardHref(slug) + "/" + encodeURIComponent(task);

const planWaitLabels: Readonly<Record<string, string>> = {
  prerequisite: "等待依赖",
  dependency: "存在前置顺序",
  write_scope: "写入范围重叠",
  scope_overlap: "等待写入范围释放",
  write_scope_conflict: "等待写入范围释放",
  serial_group: "计划指定串行",
  project_capacity: "项目并发上限",
  project_slots: "项目并发上限",
  repository_capacity: "仓库并发上限",
  other_write_scope: "其他任务写入范围未知",
  paused: "调度已暂停",
  model_capacity: "模型容量",
};

function PlanExecution({ plan, slug }: { plan: PlanExecutionComparison; slug: string }) {
  const selected = plan.nodes[plan.selected];
  if (!selected) return null;
  const pairs = plan.pairs.filter(
    ({ nodes }) => selected.task_key === plan.plan_task_key || nodes.includes(plan.selected),
  );
  const label = (key: string) => {
    const node = plan.nodes[key];
    return node ? <a href={taskHref(slug, node.task_key)}>{node.title}</a> : key;
  };
  return (
    <section>
      <details>
        <summary>计划与执行对照 · 第 {plan.version} 版</summary>
        {pairs.map(
          ({ nodes: [left, right], planned_parallel, plan_reasons, paths, actual_overlap }) => (
            <p key={left + ":" + right}>
              {label(left)}、{label(right)} · 计划
              {planned_parallel === null ? "并发未知" : planned_parallel ? "可并行" : "需分别执行"}
              {plan_reasons.length > 0 &&
                "（" +
                  plan_reasons.map((reason) => planWaitLabels[reason] ?? reason).join("、") +
                  "）"}
              {paths.length > 0 &&
                " · " + paths.map(([a, b]) => (a === b ? a : a + " ↔ " + b)).join("、")}
              {" · 实际"}
              {actual_overlap === null ? "未知" : actual_overlap ? "执行重叠" : "执行未重叠"}
            </p>
          ),
        )}
        <ul>
          {Object.entries(plan.nodes).map(([key, node]) => (
            <li key={key}>
              {label(key)} · 运行记录 {node.runs.length} 条 · 等待{" "}
              {node.waits?.length
                ? [
                    ...new Set(node.waits.map(({ reason }) => planWaitLabels[reason] ?? reason)),
                  ].join("、")
                : "暂无记录"}
              {" · 返工 "}
              {node.reworks ?? "未知"}
              {node.candidate_replacements.length > 0 &&
                " · 更换失败候选 " + node.candidate_replacements.length + " 次"}
            </li>
          ))}
        </ul>
      </details>
    </section>
  );
}

export function taskTitle(task: Task | undefined) {
  const title = task?.linear_identifier ? task.title : businessText(task?.title ?? "", "项目任务");
  if (!task?.linear_identifier) return title;
  const sourcePrefix = `[${task.linear_identifier}]`;
  const projectPrefix = /^\[[^\]\r\n]+\]\s*/;
  function stripSource(value: string) {
    return value.startsWith(sourcePrefix) ? value.slice(sourcePrefix.length).trimStart() : value;
  }
  return stripSource(stripSource(title).replace(projectPrefix, "")) || "项目任务";
}

const pendingColumns = {
  planning: { label: pickupLaneLabels.roadmap },
  runway: { label: pickupLaneLabels.run_queue },
  other: { label: "待整理或受阻" },
};

export function pendingColumn(status: string, node?: Pick<GraphNode, "state" | "lane">) {
  if (node?.lane !== "external_wait") {
    const state = node?.state;
    if (state === "Backlog" || (!state && status === "待排期")) return "planning";
    const ready = state === "Todo" || state === "Ready";
    if (ready && node?.lane === "roadmap") return "planning";
    if (ready || (!state && (status === "待安排" || status === "可以开始"))) return "runway";
  }
  return "other";
}

const importedStates: Record<string, string> = {
  "In Review": "待评审",
  "In Progress": "进行中",
  Backlog: "待排期",
  Todo: "待办",
  Ready: "可开始",
  Blocked: "受阻",
  Triage: "待整理",
};
const relationLabels: Record<string, readonly [string, string]> = {
  hard_blocks: ["前置任务", "阻塞的后续任务"],
  contract_then_parallel: ["依赖的约定", "依赖此约定"],
  parent_rollup: ["汇总依赖", "关联汇总"],
  related: ["相关任务", "相关任务"],
};

export function projectRunStatus(
  project: Pick<Project, "health" | "running">,
  concurrency?: number,
) {
  if (project.health === "paused") return { label: "已暂停", tone: "neutral" };
  if (project.running > 0) {
    return {
      label:
        "巡航中 · " + (concurrency ? `${project.running}/${concurrency}` : count(project.running)),
      tone: "info",
    };
  }
  return { label: "待命中", tone: "neutral" };
}

export function ProjectMetrics({
  overview,
  oldest,
  showProjectList = false,
}: {
  overview: Overview;
  oldest: number;
  showProjectList?: boolean;
}) {
  const { projects, summary } = overview;
  const running = projects.filter((project) => project.running > 0).length;
  const reviewing = projects.filter((project) => project.in_review > 0).length;
  const metrics = [
    { label: "活跃项目", value: summary.active_projects, detail: `${count(running)} 个在跑` },
    {
      label: "运行中",
      value: summary.running_tasks,
      detail: running ? `${count(running)} 个项目` : "",
      to: showProjectList ? "#project-list" : "#/projects",
    },
    {
      label: "待验收",
      value: summary.in_review_tasks,
      detail: reviewing ? `${count(reviewing)} 个项目` : "",
    },
    {
      label: "待拍板",
      value: summary.pending_decisions,
      detail: oldest > 0 ? "最久 " + waiting(oldest) : "",
      tone: "warning",
      to: showProjectList ? "#/" : undefined,
    },
    {
      label: "今日完成",
      value: summary.done_today ?? summary.done_today_verified ?? null,
      detail:
        summary.done_today === null && summary.done_today_verified !== undefined ? "已核实" : "",
      tone: "success",
    },
  ];

  return (
    <section className="metrics" aria-label="项目统计">
      {metrics.map(({ label, value, detail, tone, to }) => {
        const contents = (
          <>
            <span>{label}</span>
            <strong>{value === null ? "未知" : count(value)}</strong>
            {detail && <small>{detail}</small>}
            {tone && !!value && <Dot tone={tone} />}
          </>
        );
        const className = `metric surface ${value && tone ? tone : ""}`;
        if (to === "#project-list") {
          return (
            <button
              key={label}
              className={className}
              onClick={() =>
                document.getElementById("project-list")?.scrollIntoView({ block: "start" })
              }
            >
              {contents}
            </button>
          );
        }
        return to ? (
          <a key={label} className={className} href={to}>
            {contents}
          </a>
        ) : (
          <div key={label} className={className}>
            {contents}
          </div>
        );
      })}
    </section>
  );
}

export function Projects({
  overview,
  oldest,
  attention,
  revision,
  canOperate,
  onChange,
}: {
  overview: Overview;
  oldest: number;
  attention: boolean;
  revision: number;
  canOperate: boolean;
  onChange: () => void;
}) {
  const configurations = useRegisteredProjects(revision);
  const bySlug = new Map(configurations.projects?.map((project) => [project.slug, project]));
  const visible = overview.projects.filter(
    (project) => !attention || project.health === "attention",
  );
  return (
    <>
      <ProjectMetrics overview={overview} oldest={oldest} showProjectList />
      {visible.length ? (
        <div className="project-grid" id="project-list">
          {visible.map((project) => {
            const configuration = bySlug.get(project.slug);
            const name = businessText(project.name, "项目");
            return (
              <ProjectCard
                key={project.slug}
                project={project}
                name={name}
                concurrency={configuration?.max_concurrent}
                menu={
                  <ProjectManagement
                    canOperate={canOperate}
                    onChange={onChange}
                    settings={{
                      name,
                      slug: project.slug,
                      configuration,
                      loading: !configurations.projects && !configurations.failed,
                      reload: configurations.reload,
                    }}
                  />
                }
              />
            );
          })}
        </div>
      ) : (
        <Empty heading={attention ? "当前没有需要关注的项目" : "当前没有项目"} />
      )}
    </>
  );
}

function ProjectCard({
  project,
  name,
  concurrency,
  menu,
}: {
  project: Project;
  name: string;
  concurrency: number | undefined;
  menu: ReactNode;
}) {
  const status = projectRunStatus(project, concurrency);
  const stats = [
    { label: "待拍板", value: project.pending_decisions, tone: "warning" },
    { label: "执行中", value: project.running, tone: "info" },
    { label: "待验收", value: project.in_review, tone: "review" },
    { label: "待推进", value: project.pending_tasks, tone: "neutral" },
    { label: "已完成", value: project.done, tone: "success" },
  ];
  return (
    <article className="project-card surface">
      <div className="project-title">
        <h2 className="truncate">
          <a href={boardHref(project.slug)} className="project-card-link">
            {name}
          </a>
        </h2>
        <span className={`health-label ${status.tone}`}>
          <Dot tone={status.tone} />
          {status.label}
        </span>
        {menu}
      </div>
      <div className="distribution" aria-hidden="true">
        {stats
          .filter((item) => item.value)
          .map(({ label, value, tone }) => (
            <span key={label} className={tone} style={{ flexGrow: value ?? 0 }} />
          ))}
      </div>
      <div className="project-counts">
        {stats.map(({ label, value, tone }) => (
          <span key={label}>
            <Dot tone={tone} />
            <small>{label}</small>
            <strong>{value == null ? "未知" : count(value)}</strong>
          </span>
        ))}
      </div>
    </article>
  );
}

function BoardProjectSettings({
  slug,
  name,
  revision,
  onChange,
}: {
  slug: string;
  name: string;
  revision: number;
  onChange: () => void;
}) {
  const configurations = useRegisteredProjects(revision);
  return (
    <ProjectManagement
      direct
      canOperate
      onChange={onChange}
      settings={{
        slug,
        name,
        configuration: configurations.projects?.find((project) => project.slug === slug),
        loading: !configurations.projects && !configurations.failed,
        reload: configurations.reload,
      }}
    />
  );
}

function BoardQueueControls({ slug, onChange }: { slug: string; onChange: () => void }) {
  const { fetch } = useAutoLoop();
  const [open, setOpen] = useState(false);
  const [confirmStop, setConfirmStop] = useState(false);
  const [paused, setPaused] = useState<boolean>();
  const [busy, setBusy] = useState(false);
  const [loadError, setLoadError] = useState(false);
  const endpoint = "/projects/" + encodeURIComponent(slug);

  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    void autoLoopJson<{ paused: boolean }>(
      fetch,
      endpoint + "/preflight",
      undefined,
      controller.signal,
    )
      .then((result) => {
        if (!controller.signal.aborted) setPaused(result.paused);
      })
      .catch(() => {
        if (!controller.signal.aborted) setLoadError(true);
      });
    return () => controller.abort();
  }, [fetch, endpoint, open]);

  async function controlQueue(action: "pause" | "resume" | "stop") {
    if (busy) return;
    setBusy(true);
    try {
      const receipt = await autoLoopJson<{
        paused: boolean;
        stopping?: number;
        stop_unconfirmed?: string[];
      }>(fetch, endpoint + "/queue", { action });
      const unconfirmed = receipt.stop_unconfirmed?.length ?? 0;
      toastManager.add({
        title:
          action === "stop"
            ? `已暂停领单，已请求停止 ${receipt.stopping ?? 0} 项`
            : receipt.paused
              ? "已暂停领单"
              : "已恢复领单",
        ...(unconfirmed ? { description: `另有 ${unconfirmed} 项尚未确认停止。` } : {}),
        type: unconfirmed ? "warning" : "success",
      });
      setOpen(false);
      setConfirmStop(false);
      onChange();
    } catch (error) {
      toastManager.add({
        title: "项目调度操作失败",
        description: error instanceof Error ? error.message : "请重试。",
        type: "error",
      });
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <Popover
        open={open}
        onOpenChange={(next) => {
          if (next) {
            setPaused(undefined);
            setLoadError(false);
          }
          setOpen(next);
        }}
      >
        <PopoverTrigger
          render={<Button aria-label="项目调度操作" variant="outline" size="icon-sm" />}
        >
          <ChevronDown aria-hidden="true" />
        </PopoverTrigger>
        <PopoverPopup align="end" padding="compact">
          <div className="grid gap-1">
            {paused === undefined ? (
              <p role="status" className="px-2 py-1 text-sm">
                {loadError ? "暂时无法读取调度状态" : "正在读取调度状态…"}
              </p>
            ) : (
              <>
                <Button
                  size="sm"
                  variant="ghost"
                  disabled={busy}
                  onClick={() => void controlQueue(paused ? "resume" : "pause")}
                >
                  {paused ? "恢复领单" : "软暂停领单"}
                </Button>
                <Button
                  size="sm"
                  variant="ghost"
                  disabled={busy}
                  onClick={() => {
                    setOpen(false);
                    setConfirmStop(true);
                  }}
                >
                  急停项目
                </Button>
              </>
            )}
          </div>
        </PopoverPopup>
      </Popover>
      <Dialog
        open={confirmStop}
        onOpenChange={(next) => {
          if (!busy) setConfirmStop(next);
        }}
      >
        <DialogPopup showCloseButton={false}>
          <DialogHeader>
            <DialogTitle>急停项目</DialogTitle>
            <DialogDescription>暂停新领单，并请求停止当前正在执行的任务。</DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button
              size="sm"
              variant="outline"
              disabled={busy}
              onClick={() => setConfirmStop(false)}
            >
              取消
            </Button>
            <Button
              size="sm"
              variant="destructive"
              disabled={busy}
              onClick={() => void controlQueue("stop")}
            >
              确认急停
            </Button>
          </DialogFooter>
        </DialogPopup>
      </Dialog>
    </>
  );
}

export function ProjectBoard({
  slug,
  demo,
  handled,
  deferred,
  items,
  actions,
  project,
  revision,
  events,
  refreshedAt,
  linkedTask,
  draftKey,
  proposalKey,
  canOperate,
  onChange,
}: {
  slug: string;
  demo: boolean;
  handled: Set<string>;
  deferred: Set<string>;
  items: Decision[];
  actions: DecisionActions;
  project?: Project | undefined;
  revision: number;
  events: Event[];
  refreshedAt: string;
  canOperate: boolean;
  onChange: () => void;
  linkedTask?: string | undefined;
  draftKey?: string | undefined;
  proposalKey?: string | undefined;
}) {
  const { api } = useAutoLoop();
  const [remote, setRemote] = useState<Board>();
  const [problem, setProblem] = useState(false);
  const [reload, setReload] = useState(0);
  const [expanded, setExpanded] = useState("");
  const [demoTask, setDemoTask] = useState("");
  const positionKey = "autoloop-board:" + slug;
  const [allDone, setAllDone] = useState(
    () => sessionStorage.getItem(positionKey + ":done") === "true",
  );
  const [showGraph, setShowGraph] = useState(
    () => sessionStorage.getItem("autoloop-project-view") === "graph",
  );
  const decisionKeys = JSON.stringify(
    items
      .filter((item) => item.project_slug === slug)
      .map((item) => item.gate_id)
      .sort(),
  );

  useEffect(() => {
    if (demo) return;
    const ctrl = new AbortController();
    let retry: number | undefined;
    setProblem(false);
    async function readBoard(retryConnection: boolean) {
      try {
        const board = await api.board(slug, ctrl.signal);
        if (ctrl.signal.aborted) return;
        setRemote(board);
        setProblem(false);
      } catch (error) {
        if (ctrl.signal.aborted) return;
        if (retryConnection && (!(error instanceof RequestError) || error.status >= 500)) {
          retry = window.setTimeout(() => void readBoard(false), 500);
        } else {
          setProblem(true);
        }
      }
    }
    void readBoard(true);
    return () => {
      window.clearTimeout(retry);
      ctrl.abort();
    };
  }, [slug, demo, reload, revision, refreshedAt, decisionKeys]);
  useEffect(() => {
    setExpanded((key) =>
      items.some((item) => item.project_slug === slug && item.task_key === key) ? key : "",
    );
  }, [items, slug]);

  const board = demo ? demoBoard(slug, handled, deferred) : remote;
  const boardReady = board?.project.slug === slug;
  useEffect(() => {
    if (!boardReady) return;
    const scroll = document.querySelector(".autoloop-shell .workspace");
    const columns = scroll?.querySelector(".board");
    const graph = scroll?.querySelector(".dependency-viewport");
    if (!scroll) return;
    const saved = sessionStorage.getItem(positionKey);
    if (saved) {
      const [top, left, graphTop, graphLeft] = saved.split(",").map(Number);
      scroll.scrollTop = top ?? 0;
      if (columns) columns.scrollLeft = left ?? 0;
      if (graph) {
        graph.scrollTop = graphTop ?? 0;
        graph.scrollLeft = graphLeft ?? 0;
      }
    }
    function save() {
      if (!scroll) return;
      sessionStorage.setItem(
        positionKey,
        [
          scroll.scrollTop,
          columns?.scrollLeft ?? 0,
          graph?.scrollTop ?? 0,
          graph?.scrollLeft ?? 0,
        ].join(","),
      );
    }
    scroll.addEventListener("scroll", save, true);
    return () => scroll.removeEventListener("scroll", save, true);
  }, [boardReady, positionKey, showGraph]);
  if (!board || board.project.slug !== slug) {
    return problem || demo ? (
      <Empty heading="暂时无法打开该项目">
        <div className="empty-actions">
          {!demo && (
            <button className="outline-button" onClick={() => setReload(reload + 1)}>
              重新加载
            </button>
          )}
          <a className="outline-button" href="#/projects">
            返回项目总览
          </a>
        </div>
      </Empty>
    ) : (
      <Skeleton kind="board-skeleton" />
    );
  }
  const tasksByColumn = new Map(board.columns.map((col) => [col.key, col.tasks]));
  const pending = { runway: [] as Task[], planning: [] as Task[], other: [] as Task[] };
  for (const task of tasksByColumn.get("ready") ?? []) {
    pending[pendingColumn(task.status_label, board.graph?.nodes[task.task_key])].push(task);
  }
  const pendingLane = (key: keyof typeof pendingColumns) => ({
    key,
    column: "ready" as const,
    ...pendingColumns[key],
    tasks: pending[key],
  });
  const boardColumn = (column: ColumnKey) => ({
    key: column,
    column,
    label: columns[column].label,
    tasks: tasksByColumn.get(column) ?? [],
  });
  const displayColumns = [
    pendingLane("planning"),
    pendingLane("runway"),
    boardColumn("in_progress"),
    boardColumn("in_review"),
    boardColumn("done"),
    boardColumn("waiting_human"),
    pendingLane("other"),
  ];
  const decisionFor = (task: Task) =>
    items.find((item) => item.project_slug === slug && item.task_key === task.task_key);
  const detailKey = demo ? demoTask : linkedTask;
  const detailColumn = board.columns.find((col) =>
    col.tasks.some((task) => task.task_key === detailKey),
  );
  const detailTask = detailColumn?.tasks.find((task) => task.task_key === detailKey);
  const graphVisible = showGraph || !!draftKey || !!proposalKey;
  const projectStatus = projectRunStatus(
    project ?? { health: "healthy", running: tasksByColumn.get("in_progress")?.length ?? 0 },
  );
  const gridTemplateColumns = displayColumns
    .map(({ tasks }) => (tasks.length ? "minmax(168px, 1fr)" : "104px"))
    .join(" ");

  function refreshBoard() {
    setReload((value) => value + 1);
    onChange();
  }

  function open(task: Task) {
    if (demo) setDemoTask(task.task_key);
    else location.hash = taskHref(slug, task.task_key);
  }

  function close() {
    if (demo) setDemoTask("");
    else location.replace(boardHref(slug));
  }

  function taskArchived(taskKey: string) {
    setRemote((current) => {
      if (!current || current.project.slug !== slug) return current;
      const graph = current.graph;
      const nodes = { ...graph?.nodes };
      delete nodes[taskKey];
      return {
        ...current,
        columns: current.columns.map((column) => ({
          ...column,
          tasks: column.tasks.filter((task) => task.task_key !== taskKey),
        })),
        ...(graph && {
          graph: {
            ...graph,
            nodes,
            links: graph.links.filter(({ from, to }) => from !== taskKey && to !== taskKey),
          },
        }),
      };
    });
    if (location.hash === taskHref(slug, taskKey)) close();
    refreshBoard();
  }

  return (
    <>
      <div className="board-toolbar">
        <div className="board-identity">
          <a href="#/projects" className="board-back" aria-label="返回项目总览">
            <ChevronLeft size={16} aria-hidden="true" />
            <span>项目总览</span>
          </a>
          <h1>{businessText(board.project.name, "项目看板")}</h1>
          <span className="board-status">
            <Dot tone={projectStatus.tone} />
            {projectStatus.label}
          </span>
        </div>
        <div className="segmented board-view" role="group" aria-label="项目视图">
          <button
            type="button"
            aria-pressed={!graphVisible}
            onClick={() => {
              setShowGraph(false);
              sessionStorage.setItem("autoloop-project-view", "columns");
              if (draftKey || proposalKey) close();
            }}
          >
            列状看板
          </button>
          <button
            type="button"
            aria-pressed={graphVisible}
            onClick={() => {
              setShowGraph(true);
              sessionStorage.setItem("autoloop-project-view", "graph");
            }}
          >
            关联画板
          </button>
        </div>
        {canOperate && !demo && (
          <div className="board-actions">
            <ProjectRequirementChatButton slug={slug} />
            <BoardProjectSettings
              slug={slug}
              name={board.project.name}
              revision={reload}
              onChange={refreshBoard}
            />
            <div className="board-start">
              <StartControl slug={slug} onChange={refreshBoard} />
              <BoardQueueControls slug={slug} onChange={refreshBoard} />
            </div>
          </div>
        )}
      </div>
      {problem && (
        <p className="refresh-status" role="status">
          暂时无法刷新看板。
          <button className="text-button" onClick={() => setReload(reload + 1)}>
            重新加载
          </button>
        </p>
      )}
      {graphVisible ? (
        <DependencyGraph
          key={proposalKey ? "proposal:" + proposalKey : draftKey || "graph"}
          board={board}
          canOperate={canOperate && !demo}
          draftKey={draftKey}
          linkedProposal={proposalKey ? { key: proposalKey, close } : undefined}
          titleFor={taskTitle}
          onOpen={open}
          onChange={refreshBoard}
        />
      ) : (
        <div className="board" style={{ gridTemplateColumns }}>
          {displayColumns.map(({ key: id, column: key, label, tasks }) => {
            const shown = key === "done" && !allDone ? tasks.slice(0, 5) : tasks;
            return (
              <section
                key={id}
                aria-label={label}
                className={key === "done" ? "board-column done-column" : "board-column"}
              >
                <BoardColumnHeading column={key} label={label} total={tasks.length} />
                {tasks.length === 0 ? (
                  <p className="column-empty">暂无</p>
                ) : (
                  <>
                    <div className={`tasks ${key === "done" && allDone ? "all-done" : ""}`}>
                      {shown.map((task) => {
                        const decision = key === "waiting_human" ? decisionFor(task) : undefined;
                        if (decision && task.task_key === expanded) {
                          return (
                            <div className="inline-decision" key={task.task_key}>
                              <button
                                className="icon-button close-inline"
                                type="button"
                                aria-label="收起拍板卡"
                                onClick={() => setExpanded("")}
                              >
                                <X size={16} />
                              </button>
                              <DecisionCard
                                item={decision}
                                project={project}
                                primary
                                actions={actions}
                                demo={demo}
                                inline
                              />
                            </div>
                          );
                        }
                        const status = businessText(task.status_label);
                        const blocked =
                          board.graph?.nodes[task.task_key]?.state === "Blocked" ||
                          /^(?:遇到阻碍|已阻塞|受阻|执行失败|验收失败|复验失败)$/.test(status);

                        return (
                          <button
                            className="task-card surface"
                            key={task.task_key}
                            data-blocked={blocked || undefined}
                            onClick={() => (decision ? setExpanded(task.task_key) : open(task))}
                          >
                            <span className="task-card-top">
                              {task.task_number ? (
                                <small className="task-number">{task.task_number}</small>
                              ) : (
                                <span />
                              )}
                              {task.priority && <TaskPriority label={task.priority} />}
                            </span>
                            <span className="task-title clamp">{taskTitle(task)}</span>
                            <span className="task-chips">
                              {status && <TaskStatus label={status} column={key} />}
                            </span>
                          </button>
                        );
                      })}
                    </div>
                    {key === "done" && tasks.length > 5 && (
                      <button
                        className="text-button show-done"
                        aria-expanded={allDone}
                        onClick={() => {
                          sessionStorage.setItem(positionKey + ":done", String(!allDone));
                          setAllDone(!allDone);
                        }}
                      >
                        {allDone ? "收起已完成事项" : `查看全部 ${count(tasks.length)} 项`}
                      </button>
                    )}
                  </>
                )}
              </section>
            );
          })}
        </div>
      )}
      {detailKey && (
        <TaskDrawer
          key={detailKey}
          slug={slug}
          taskKey={detailKey}
          task={detailTask}
          canOperate={canOperate}
          onChange={onChange}
          onArchived={() => taskArchived(detailKey)}
          column={detailColumn?.key}
          project={board.project.name}
          projectCard={project}
          refreshedAt={refreshedAt}
          revision={revision}
          demo={demo}
          actions={actions}
          events={events
            .filter((event) => event.slug === slug && event.taskKey === detailKey)
            .slice(0, 3)}
          close={close}
        />
      )}
    </>
  );
}

function TaskDrawer({
  slug,
  taskKey,
  canOperate,
  onChange,
  onArchived,
  task,
  column,
  project,
  projectCard,
  events,
  demo,
  actions,
  refreshedAt,
  revision,
  close,
}: {
  slug: string;
  taskKey: string;
  canOperate: boolean;
  onChange: () => void;
  onArchived: () => void;
  task?: Task | undefined;
  column?: ColumnKey | undefined;
  project: string;
  projectCard?: Project | undefined;
  events: Event[];
  demo: boolean;
  actions: DecisionActions;
  refreshedAt: string;
  revision: number;
  close: () => void;
}) {
  const { api, environmentId, fetch: engineFetch } = useAutoLoop();
  const [detail, setDetail] = useState<TaskDetail>();
  const [recheckError, setRecheckError] = useState("");
  const [problem, setProblem] = useState(false);
  const [reload, setReload] = useState(0);
  useEffect(() => {
    if (demo) return;
    const ctrl = new AbortController();
    api
      .task(slug, taskKey, ctrl.signal)
      .then((data) => {
        if (ctrl.signal.aborted) return;
        setDetail((current) =>
          current && (current.version ?? 0) > (data.version ?? 0) ? current : data,
        );
        setProblem(false);
      })
      .catch(() => {
        if (!ctrl.signal.aborted) setProblem(true);
      });
    return () => ctrl.abort();
  }, [slug, taskKey, demo, refreshedAt, revision, reload]);
  const visible = detail?.task ?? task;
  const updated = businessText(visible?.updated_label ?? "");
  const recent = demo
    ? events
    : detail?.recent_events.map((event) => ({ id: event.event_id, title: event.title }));
  function reloadDetail() {
    setReload((value) => value + 1);
  }

  function saveDetail(next: TaskDetail | undefined, version: number) {
    setDetail((current) => {
      if ((current?.version ?? 0) > (next?.version ?? version)) return current;
      return next ?? (current && { ...current, version });
    });
    reloadDetail();
    onChange();
  }
  const technical = detail && (
    <>
      {detail.execution && (
        <section>
          <h3>Agent 执行</h3>
          <p>
            {[detail.execution.provider, detail.execution.model, detail.execution.effort]
              .filter(Boolean)
              .join(" · ")}
          </p>
          {detail.delivery_contract && (
            <p>
              {
                (
                  {
                    verify: "交付验证报告",
                    artifact: "交付资料",
                    change_behavior: "交付可用行为",
                    implementation: "交付实现",
                  } as Record<string, string>
                )[detail.delivery_contract.intent]
              }
              {detail.delivery_contract.environment && " · " + detail.delivery_contract.environment}
            </p>
          )}
          {detail.execution.phase &&
            !["failed", "done", "review", "checking"].includes(detail.execution.status) && (
              <p>
                {
                  (
                    {
                      preparing: "准备工作树",
                      queued: "等待 Agent",
                      starting: "正在启动 Agent",
                      running: "Agent 正在执行",
                      waiting: "等待会话输入",
                    } as Record<string, string>
                  )[detail.execution.phase]
                }
              </p>
            )}
          {detail.execution.outcome && (
            <details open={detail.execution.outcome.status !== "passed"}>
              <summary>
                {
                  (
                    {
                      passed: "业务场景已通过",
                      failed: "业务场景未全部达标",
                      unverified: "尚缺业务结果",
                    } as Record<string, string>
                  )[detail.execution.outcome.status]
                }{" "}
                · {detail.execution.outcome.profile}
              </summary>
              <ul>
                {detail.execution.outcome.scenarios.map((item) => (
                  <li key={item.id}>
                    {item.id} ·{" "}
                    {
                      (
                        { passed: "通过", failed: "未达标", unverified: "未验证" } as Record<
                          string,
                          string
                        >
                      )[item.status]
                    }
                    {item.actual && " · " + item.actual}
                  </li>
                ))}
              </ul>
            </details>
          )}
          {detail.recovery_analysis ? (
            <p>
              <a
                href={
                  "#/projects/" +
                  encodeURIComponent(slug) +
                  "/" +
                  encodeURIComponent(detail.recovery_analysis.key)
                }
              >
                {detail.recovery_analysis.state === "done" ? "查看恢复方案" : "查看恢复分析"}
              </a>
              {" · "}
              {
                (
                  {
                    queued: "待执行",
                    starting: "正在启动",
                    running: "正在分析",
                    waiting: "等待输入",
                    checking: "正在核对",
                    done: "已交付",
                    failed: "分析失败",
                    stopped: "已停止",
                  } as Record<string, string>
                )[detail.recovery_analysis.state]
              }
            </p>
          ) : (
            detail.execution.next_action === "plan" && <p>需要修订原卡的实现范围或交付计划。</p>
          )}
          {detail.execution.next_action === "evidence" && <p>需要补齐缺失的原场景证据。</p>}
          {detail.execution.issue && (
            <p style={{ whiteSpace: "pre-line" }}>
              {detail.execution.issue.replaceAll("；", "；\n")}
            </p>
          )}
          {!!detail.execution_history?.length && (
            <details>
              <summary>此前执行（{detail.execution_history.length}）</summary>
              <ol>
                {detail.execution_history.map((attempt, index) => (
                  <li key={JSON.stringify(attempt)}>
                    {attempt.thread ? (
                      <a
                        href={
                          "/" +
                          encodeURIComponent(environmentId) +
                          "/" +
                          encodeURIComponent(attempt.thread)
                        }
                      >
                        打开第 {index + 1} 条执行记录的会话
                      </a>
                    ) : (
                      <>执行记录 {index + 1}</>
                    )}{" "}
                    · {attempt.agent} ·{" "}
                    {(
                      {
                        completed: "已完成",
                        running: "运行中",
                        failed: "失败",
                        stopped: "已停止",
                        review: "待验收",
                        done: "已完成",
                      } as Record<string, string>
                    )[attempt.status] ?? attempt.status}
                    {attempt.reason && <p>{attempt.reason}</p>}
                  </li>
                ))}
              </ol>
            </details>
          )}
          {detail.execution.output && (
            <details>
              <summary>查看交付答复</summary>
              <p style={{ whiteSpace: "pre-wrap" }}>{detail.execution.output}</p>
            </details>
          )}
          {detail.execution.thread_id && (
            <p>
              {detail.execution.run_id && (
                <Link
                  to="/$environmentId/$threadId"
                  params={{ environmentId, threadId: ThreadId.make(detail.execution.thread_id) }}
                  search={{ autoLoopProject: slug }}
                >
                  打开任务会话
                </Link>
              )}
              {canOperate &&
                ["queued", "starting", "running", "waiting"].includes(detail.execution.status) && (
                  <button
                    type="button"
                    onClick={async () => {
                      const response = await engineFetch(
                        "/projects/" +
                          encodeURIComponent(slug) +
                          "/tasks/" +
                          encodeURIComponent(taskKey) +
                          "/stop",
                        {
                          method: "POST",
                          headers: { "Content-Type": "application/json" },
                          body: JSON.stringify({ key: newRequestId().replaceAll("-", "") }),
                        },
                      );
                      if (response.ok) onChange();
                    }}
                  >
                    停止执行
                  </button>
                )}
            </p>
          )}
          {canOperate && detail.execution.can_recheck && (
            <button
              type="button"
              onClick={async () => {
                setRecheckError("");
                try {
                  const response = await engineFetch(
                    "/projects/" +
                      encodeURIComponent(slug) +
                      "/tasks/" +
                      encodeURIComponent(taskKey) +
                      "/recheck",
                    {
                      method: "POST",
                      headers: { "Content-Type": "application/json" },
                      body: JSON.stringify({ key: newRequestId() }),
                    },
                  );
                  if (!response.ok) {
                    const body = await response.json();
                    throw new Error(typeof body.error === "string" ? body.error : "无法启动复验");
                  }
                  setReload((r) => r + 1);
                  onChange();
                } catch (error) {
                  setRecheckError(error instanceof Error ? error.message : "复验请求失败");
                }
              }}
            >
              {detail.execution.next_action === "environment" ? "环境恢复后复验" : "复验原交付物"}
            </button>
          )}
          {recheckError && <p role="alert">{recheckError}</p>}
          {(
            [
              ["候选提交", detail.execution.head],
              ["集成版本", detail.execution.integration],
              ["验收证据", detail.execution.evidence],
              ["工作树", detail.execution.worktree],
            ] as const
          ).map(([label, value]) =>
            value ? (
              <p key={label}>
                {label} <code>{value}</code>
              </p>
            ) : null,
          )}
          {detail.execution.run_id ? (
            <p>
              运行记录 <code>{detail.execution.run_id}</code>
            </p>
          ) : (
            detail.execution.status !== "needs_input" && <p>{detail.task.status_label}</p>
          )}
        </section>
      )}
      {canOperate && (detail?.state === "InProgress" || detail?.state === "InReview") && (
        <LiveControls taskKey={taskKey} />
      )}
      {!!detail?.relations?.length && (
        <section>
          <h3>任务关系</h3>
          <ul className="task-relations">
            {detail.relations.map((r) => (
              <li key={r.slug + "/" + r.key + "/" + r.kind + "/" + r.outgoing}>
                <span>{relationLabels[r.kind]?.[r.outgoing ? 0 : 1] ?? "相关任务"}</span>
                <a href={taskHref(r.slug, r.key)}>
                  <span>{r.label}</span>
                  <ArrowUpRight size={14} aria-hidden="true" />
                </a>
              </li>
            ))}
          </ul>
        </section>
      )}
      {detail?.waiting_reason && <p>{detail.waiting_reason}</p>}
      {detail?.delivery && (
        <p className="task-delivery">
          用时 {Math.floor(detail.delivery.elapsed_seconds / 60)} 分{" "}
          {detail.delivery.elapsed_seconds % 60} 秒{" · "}返工 {detail.delivery.reworks} 次
          {detail.delivery.over_budget && " · 超出交付目标"}
        </p>
      )}
      {detail.plan_execution && (
        <PlanExecution plan={detail.plan_execution} slug={detail.project.slug} />
      )}
      {!!detail?.steps.length && (
        <section>
          <h3>执行步骤</h3>
          <ol className="drawer-steps">
            {detail.steps
              .filter((step) => step.title)
              .map((step) => (
                <li key={step.type}>{step.title}</li>
              ))}
          </ol>
        </section>
      )}
      {!!recent?.some((event) => event.title) && (
        <section>
          <h3>最近动态</h3>
          {recent
            .filter((event) => event.title)
            .map((event) => (
              <p key={event.id}>{event.title}</p>
            ))}
        </section>
      )}
      {!!detail.pending_decisions.length && (
        <section id="task-pending-decisions" tabIndex={-1}>
          <h3>待我拍板</h3>
          {detail.pending_decisions.map((item, index) => (
            <DecisionCard
              key={item.gate_id}
              item={item}
              project={projectCard}
              primary={index === 0}
              actions={actions}
              demo={false}
              inline
            />
          ))}
        </section>
      )}
    </>
  );
  return (
    <TaskDrawerFrame close={close}>
      <header className="task-toolbar">
        <div className="task-toolbar-id">
          <span className="drag-indicator" aria-hidden="true" />
          {visible?.task_number && <span className="task-number">{visible.task_number}</span>}
        </div>
        <div className="task-toolbar-actions">
          {canOperate &&
            detail &&
            (detail.can_edit_content ||
              (detail.state === "Blocked" &&
                (detail.execution?.run_status === "failed" ||
                  detail.execution?.run_status === "stopped"))) &&
            detail.execution?.status !== "queued" &&
            (!detail.execution?.next_action || detail.execution.next_action === "resume") && (
              <StartControl
                slug={slug}
                task={taskKey}
                retry={detail.execution?.status === "needs_input" || detail.state === "Blocked"}
                onChange={() => {
                  setReload((value) => value + 1);
                  onChange();
                }}
              />
            )}
          {canOperate && detail && (
            <TaskArchiveButton detail={detail} onArchived={onArchived} onRefresh={reloadDetail} />
          )}
          <button className="icon-button" type="button" aria-label="关闭详情" onClick={close}>
            <X size={16} />
          </button>
        </div>
      </header>
      <div className="drawer-content">
        {detail ? (
          <>
            <TaskEditor
              detail={detail}
              title={taskTitle(detail.task)}
              column={column}
              project={businessText(detail.project.name || project, "项目")}
              updated={updated}
              sourceState={
                detail.source_state
                  ? (importedStates[detail.source_state] ?? detail.source_state)
                  : undefined
              }
              canOperate={canOperate}
              saved={saveDetail}
              refresh={reloadDetail}
              slug={slug}
            >
              {technical}
            </TaskEditor>
            {detail.execution && <DesktopDelivery task={taskKey} />}
            <TaskCopilotPanel
              detail={detail}
              canOperate={canOperate}
              onApplied={(version) => saveDetail(undefined, version)}
              onRefresh={reloadDetail}
            />
          </>
        ) : (
          <>
            <h2 id="drawer-title">{plainTaskTitle(taskTitle(visible)) || "任务详情"}</h2>
            {!demo && !problem && <Skeleton count={1} />}
          </>
        )}
        {problem && (
          <p role="status">
            暂时无法载入任务详情。{" "}
            <button className="text-button" onClick={() => setReload(reload + 1)}>
              重新加载
            </button>
          </p>
        )}
      </div>
    </TaskDrawerFrame>
  );
}

function TaskDrawerFrame({ close, children }: { close: () => void; children: ReactNode }) {
  const [container, setContainer] = useState<HTMLDivElement | null>(null);
  return (
    <div ref={setContainer}>
      {container && (
        <DialogPrimitive.Root
          open
          onOpenChange={(open) => {
            if (!open) close();
          }}
        >
          <DialogPrimitive.Portal container={container}>
            <DialogPrimitive.Backdrop className="drawer-backdrop" />
            <DialogPrimitive.Popup className="drawer" aria-labelledby="drawer-title">
              {children}
            </DialogPrimitive.Popup>
          </DialogPrimitive.Portal>
        </DialogPrimitive.Root>
      )}
    </div>
  );
}
