import { useEffect, useRef, useState } from "react";
import {
  ArrowLeft,
  ArrowRight,
  BrainCircuit,
  Focus,
  GitBranch,
  Minus,
  Plus,
  X,
} from "lucide-react";
import { Checkbox } from "../ui/checkbox";
import { Button } from "../ui/button";
import { Popover, PopoverPopup, PopoverTitle, PopoverTrigger } from "../ui/popover";
import { Textarea } from "../ui/textarea";
import { toastManager } from "../ui/toast";
import { AnalysisResultsDialog } from "./AnalysisResultsDialog";
import { useAutoLoop } from "./api";
import {
  taskFocus,
  type Board,
  type GraphAnalysis,
  type GraphDraft,
  type GraphEdge,
  type GraphChange,
  type Task,
  type TaskGraph,
  type TaskFocus,
} from "./model";
import { newRequestId } from "./requestId";
import "./dependencyGraph.css";
import { TaskSequence, layerLabel, type SequenceLevel } from "./TaskSequence";
import { SelectMenu } from "./ui";

const blocking = (edge: GraphEdge) =>
  edge.kind === "hard_blocks" || edge.kind === "contract_then_parallel";
const waitLabels = {
  write_scope: "写入范围重叠",
  project_capacity: "达到项目并发上限",
  serial_group: "计划要求串行",
};

function edgeStatus(edge: GraphEdge) {
  switch (edge.decision) {
    case "satisfied":
      return edge.input === "behavior" ? "已满足 · 业务验证通过" : "已满足 · 上游已交付";
    case "upstream_incomplete":
      return "未满足 · 上游尚未完成";
    case "target_unavailable":
      return "未满足 · 等待目标入口可用回执";
    case "behavior_unverified":
      return "未满足 · 业务验证尚未通过";
    default:
      return "前置状态未知";
  }
}

const sameEdge = (edge: GraphEdge, change: { from: string; to: string }) =>
  edge.kind === "hard_blocks" && change.from === edge.from && change.to === edge.to;
const CARD = { width: 228, height: 88, column: 296, row: 112, margin: 26 };
function place(keys: string[], edges: GraphEdge[]) {
  const endpoints = new Set(edges.filter(blocking).flatMap((edge) => [edge.from, edge.to]));
  const connected = keys.filter((key) => endpoints.has(key));
  const standalone = keys.filter((key) => !endpoints.has(key));
  const incoming = new Map(
    keys.map((key) => [
      key,
      edges.filter((link) => link.to === key && blocking(link)).map((link) => link.from),
    ]),
  );
  const positions = new Map<string, { x: number; y: number }>();
  const parents = new Map(keys.map((key) => [key, new Set<string>()]));
  const adjacent = new Map(keys.map((key) => [key, new Set<string>()]));
  for (const edge of edges.filter(blocking)) {
    if (!parents.has(edge.to) || !parents.has(edge.from)) continue;
    adjacent.get(edge.from)!.add(edge.to);
    adjacent.get(edge.to)!.add(edge.from);
  }
  const seen = new Set<string>();
  const groups: string[][] = [];
  for (const root of connected) {
    if (seen.has(root)) continue;
    const group = [root];
    seen.add(root);
    for (const member of group)
      for (const next of adjacent.get(member)!) {
        if (!seen.has(next)) {
          seen.add(next);
          group.push(next);
        }
      }
    groups.push(group);
  }
  let startRow = 0;
  for (const group of groups.sort((a, b) => b.length - a.length)) {
    const pending = new Set(group);
    let column = 0,
      rows = 0;
    while (pending.size) {
      let layer = [...pending].filter((key) => incoming.get(key)!.every((k) => !pending.has(k)));
      if (!layer.length) layer = [...pending];
      const center = (key: string) => {
        const placed = incoming
          .get(key)!
          .flatMap((k) => (positions.has(k) ? [positions.get(k)!.y] : []));
        return placed.length ? placed.reduce((sum, y) => sum + y, 0) / placed.length : 0;
      };
      layer.sort((a, b) => center(a) - center(b));
      layer.forEach((key, i) => {
        positions.set(key, {
          x: CARD.margin + column * CARD.column,
          y: CARD.margin + (startRow + i) * CARD.row,
        });
        const ancestors = parents.get(key)!;
        for (const k of incoming.get(key)!) {
          ancestors.add(k);
          for (const prev of parents.get(k) ?? []) ancestors.add(prev);
        }
        pending.delete(key);
      });
      rows = Math.max(rows, layer.length);
      column++;
    }
    startRow += rows + 0.5;
  }
  for (const [index, key] of standalone.entries()) {
    positions.set(key, {
      x: CARD.margin + (index % 3) * CARD.column,
      y: CARD.margin + (startRow + Math.floor(index / 3)) * CARD.row,
    });
  }
  return {
    positions,
    redundant: new Set(
      edges.filter(
        (e) =>
          blocking(e) &&
          incoming.get(e.to)?.some((p) => p !== e.from && parents.get(p)?.has(e.from)),
      ),
    ),
    width: Math.max(550, ...[...positions.values()].map(({ x }) => x + CARD.column)),
    height: Math.max(360, ...[...positions.values()].map(({ y }) => y + CARD.row)),
  };
}

function relatedTo(focus: string, edges: GraphEdge[]) {
  const related = new Set([focus]);
  for (const [source, target] of [
    ["from", "to"],
    ["to", "from"],
  ] as const) {
    const queue = [focus];
    const seen = new Set(queue);
    for (const key of queue) {
      for (const edge of edges) {
        if (edge[source] === key && !seen.has(edge[target])) {
          seen.add(edge[target]);
          queue.push(edge[target]);
          related.add(edge[target]);
        }
      }
    }
  }
  return related;
}

export function DependencyGraph({
  board,
  canOperate,
  draftKey,
  linkedProposal,
  onChange,
  onOpen,
  titleFor,
}: {
  board: Board;
  canOperate: boolean;
  draftKey?: string | undefined;
  linkedProposal?: { key: string; close: () => void } | undefined;
  onChange: () => void;
  onOpen: (task: Task) => void;
  titleFor: (task: Task) => string;
}) {
  const { api, environmentId } = useAutoLoop();
  const slug = board.project.slug;
  const [draft, setDraft] = useState<GraphDraft>();
  const [edit, setEdit] = useState<{ revision: string; key: string; changes: GraphChange[] }>();
  const [selected, setSelected] = useState("");
  const [focusChain, setFocusChain] = useState(false);
  const [otherEdges, setOtherEdges] = useState(false);
  const [zoom, setZoom] = useState(1);
  const [source, setSource] = useState("");
  const [target, setTarget] = useState("");
  const [reason, setReason] = useState("");
  const [requiredInput, setRequiredInput] = useState<"delivery" | "behavior">("delivery");
  const [analysisGoal, setAnalysisGoal] = useState("");
  const [analysisOpen, setAnalysisOpen] = useState(false);
  const filterKey = "autoloop-graph:" + slug;
  const [mode, setMode] = useState<"sequence" | "flow">(() =>
    sessionStorage.getItem(filterKey + ":mode") === "flow" ? "flow" : "sequence",
  );
  const [group, setGroup] = useState(() => sessionStorage.getItem(filterKey + ":group") ?? "");
  const [hideDone, setHideDone] = useState(
    () => sessionStorage.getItem(filterKey + ":done") !== "false",
  );
  useEffect(() => {
    sessionStorage.setItem(filterKey + ":mode", mode);
    sessionStorage.setItem(filterKey + ":group", group);
    sessionStorage.setItem(filterKey + ":done", String(hideDone));
  }, [filterKey, mode, group, hideDone]);
  const [proposalOpen, setProposalOpen] = useState(false);
  const [linkedAnalysis, setLinkedAnalysis] = useState<GraphAnalysis | null>();
  const draftAttempt = useRef<{ draft: string; key: string } | undefined>(undefined);
  const proposalAttempt = useRef<{ selection: string; key: string } | undefined>(undefined);
  const [draftReadFailed, setDraftReadFailed] = useState(false);
  const [busy, setBusy] = useState(false);
  const viewport = useRef<HTMLDivElement>(null);
  const drag = useRef<{ x: number; y: number; left: number; top: number } | null>(null);
  const [latest, ...history] = board.analyses ?? [];
  const linkedKey = linkedProposal?.key;
  const proposal = linkedKey ? linkedAnalysis : latest;
  const pendingAnalysis = board.analyses?.some((analysis) =>
    ["queued", "starting", "running", "checking", "waiting"].includes(analysis.status),
  );

  useEffect(() => {
    if (!draftKey) return;
    const ctrl = new AbortController();
    void api
      .graphDraft(draftKey, ctrl.signal)
      .then((data) => {
        if (!ctrl.signal.aborted && data.project.slug === slug) setDraft(data);
      })
      .catch(() => {
        if (!ctrl.signal.aborted) setDraftReadFailed(true);
      });
    return () => ctrl.abort();
  }, [api, draftKey, slug]);

  useEffect(() => {
    if (!linkedKey) return;
    const ctrl = new AbortController();
    void api.boardProposal(slug, linkedKey, ctrl.signal).then(
      (data) => {
        if (!ctrl.signal.aborted) setLinkedAnalysis(data);
      },
      () => {
        if (!ctrl.signal.aborted) setLinkedAnalysis(null);
      },
    );
    return () => ctrl.abort();
  }, [api, linkedKey, slug]);

  useEffect(() => {
    if (!pendingAnalysis) return;
    const interval = window.setInterval(onChange, 3000);
    return () => window.clearInterval(interval);
  }, [onChange, pendingAnalysis]);

  const tasks = new Map(
    board.columns.flatMap((column) => column.tasks).map((task) => [task.task_key, task]),
  );
  const graph: TaskGraph = board.graph ?? { revision: "", nodes: {}, links: [] };
  const nodes = { ...graph.nodes };
  let links = [...graph.links];
  for (const change of edit?.changes ?? []) {
    if (change.op === "optional") {
      const node = nodes[change.to];
      if (node) nodes[change.to] = { ...node, optional: change.value };
    } else if (change.op === "focus") {
      const node = nodes[change.to];
      if (node) nodes[change.to] = { ...node, focus: change.focus };
    } else {
      links = links.filter((edge) => !sameEdge(edge, change));
      if (change.op === "add") links.push({ ...change, kind: "hard_blocks" });
    }
  }
  const draftTasks = new Map((draft?.plan.steps ?? []).map((step) => [step.key, step]));
  if (draft) {
    for (const step of draft.plan.steps) {
      nodes[step.key] = {
        focus: step.focus,
        state: "Draft",
        parent: null,
        scope: step.paths,
        artifact: step.output,
        architecture: draft.plan.architecture,
        editable: false,
      };
      for (const { from, reason } of step.after)
        links.push({ from, to: step.key, reason, kind: "hard_blocks" });
    }
  }
  const visible = draft
    ? new Set([
        ...draftTasks.keys(),
        ...[...draftTasks.keys()].flatMap((key) => [...relatedTo(key, links.filter(blocking))]),
      ])
    : focusChain && selected
      ? relatedTo(selected, links.filter(blocking))
      : new Set(tasks.keys());
  const statesByKey = new Map(
    board.columns.flatMap(({ key, tasks }) =>
      tasks.map((task) => [task.task_key, key === "done" ? "Done" : ""] as const),
    ),
  );
  const blockingLinks = links.filter(blocking);
  const eligible = [...visible].filter((key) => {
    if (draftTasks.has(key)) return true;
    const state = nodes[key]?.state ?? statesByKey.get(key);
    return tasks.has(key) && state !== "Cancelled" && (!hideDone || draft || state !== "Done");
  });
  const groupName = (key: string) => nodes[key]?.group?.trim() ?? "";
  const businessGroups = new Map<string, string[]>();
  const ungrouped: string[] = [];
  for (const key of eligible) {
    const name = groupName(key);
    if (!name) {
      ungrouped.push(key);
      continue;
    }
    const members = businessGroups.get(name);
    if (members) members.push(key);
    else businessGroups.set(name, [key]);
  }
  const eligibleSet = new Set(eligible);
  const connected = new Set(
    blockingLinks.flatMap(({ from, to }) =>
      eligibleSet.has(from) && eligibleSet.has(to) ? [from, to] : [],
    ),
  );
  const groups = businessGroups.size
    ? [
        ...[...businessGroups]
          .sort(([a], [b]) => a.localeCompare(b, "zh"))
          .map(([name, keys]) => ({ value: `group:${name}`, label: name, keys })),
        ...(ungrouped.length ? [{ value: "ungrouped", label: "未分组", keys: ungrouped }] : []),
      ]
    : [
        { value: "chain", label: "主依赖链", keys: eligible.filter((key) => connected.has(key)) },
        {
          value: "independent",
          label: "独立任务",
          keys: eligible.filter((key) => !connected.has(key)),
        },
      ];
  const currentGroup = groups.find((entry) => entry.value === group);
  const keys = draft ? eligible : (currentGroup?.keys ?? eligible);
  const shownKeys = new Set(keys);
  const crossGroupParents = new Map<string, Set<string>>();
  if (!draft && currentGroup && businessGroups.size) {
    for (const { from, to } of blockingLinks) {
      if (!shownKeys.has(to) || shownKeys.has(from) || groupName(from) === groupName(to)) continue;
      const parents = crossGroupParents.get(to);
      if (parents) parents.add(from);
      else crossGroupParents.set(to, new Set([from]));
    }
  }
  const shown = links.filter(
    (edge) => shownKeys.has(edge.from) && shownKeys.has(edge.to) && (otherEdges || blocking(edge)),
  );

  const node = shownKeys.has(selected) ? nodes[selected] : undefined;
  const selectedTask = shownKeys.has(selected) ? tasks.get(selected) : undefined;
  const incoming = links.filter((edge) => edge.to === selected && blocking(edge));
  const outgoing = links.filter((edge) => edge.from === selected && blocking(edge));
  const satisfied = incoming.filter((edge) => edge.decision === "satisfied").length;
  const preview = draft?.plan.execution_preview;
  const planName = (key: string) => draftTasks.get(key)?.title ?? key;
  const blockedByPrerequisite = new Set(
    blockingLinks
      .filter((edge) => edge.decision && edge.decision !== "satisfied")
      .map((edge) => edge.to),
  );
  const cardName = (key: string) => {
    const task = tasks.get(key);
    return (
      task?.task_number ||
      task?.linear_identifier ||
      draftTasks.get(key)?.title ||
      (task ? titleFor(task) : /^[A-Z][A-Z0-9]*-\d+$/.test(key) ? key : "项目任务")
    );
  };
  const frontier = new Set(
    links
      .filter(
        (edge) =>
          blocking(edge) &&
          edge.decision === "upstream_incomplete" &&
          !blockedByPrerequisite.has(edge.from),
      )
      .map((edge) => edge.from),
  );

  function stage(change: GraphChange) {
    setEdit((current) =>
      current ? { ...current, changes: [...current.changes, change] } : current,
    );
  }

  async function save() {
    if (!edit || busy || !edit.changes.length) return;
    setBusy(true);
    try {
      await api.editGraph(slug, edit.revision, edit.key, edit.changes);
      setEdit(undefined);
      toastManager.add({ title: "前置调整已保存", type: "success" });
      onChange();
    } catch (error) {
      toastManager.add({
        title: "暂时无法保存依赖",
        description: error instanceof Error ? error.message : undefined,
        type: "error",
      });
    } finally {
      setBusy(false);
    }
  }

  async function analyze() {
    if (busy || edit || pendingAnalysis) return;
    setBusy(true);
    try {
      await api.analyzeGraph(
        slug,
        graph.revision,
        newRequestId(),
        selected || null,
        analysisGoal.trim(),
      );
      setAnalysisOpen(false);
      toastManager.add({ title: "已提交项目独立分析", type: "success" });
      onChange();
    } catch (error) {
      toastManager.add({
        title: "暂时无法启动独立分析",
        description: error instanceof Error ? error.message : undefined,
        type: "error",
      });
    } finally {
      setBusy(false);
    }
  }

  async function confirmDraft() {
    if (
      !draft ||
      !draftKey ||
      !canOperate ||
      busy ||
      draft.receipt ||
      !draft.plan.can_confirm ||
      draft.version !== draft.current_version
    )
      return;
    const identity = JSON.stringify([draftKey, draft.version]);
    const attempt =
      draftAttempt.current?.draft === identity
        ? draftAttempt.current
        : { draft: identity, key: newRequestId().replaceAll("-", "") };
    draftAttempt.current = attempt;
    setBusy(true);
    try {
      const confirmed = await api.confirmIntake(draftKey, draft.version, attempt.key);
      setDraft(confirmed);
      onChange();
    } catch (error) {
      toastManager.add({
        title: "暂时无法确认计划",
        description: error instanceof Error ? error.message : undefined,
        type: "error",
      });
    } finally {
      setBusy(false);
    }
  }

  async function applyProposal(indices: number[]) {
    if (!proposal || !canOperate || busy || edit || proposal.revision !== graph.revision) return;
    const selection = JSON.stringify([proposal.key, graph.revision, indices]);
    const attempt =
      proposalAttempt.current?.selection === selection
        ? proposalAttempt.current
        : { selection, key: newRequestId() };
    proposalAttempt.current = attempt;
    setBusy(true);
    try {
      await api.applyGraphProposal(
        slug,
        graph.revision,
        attempt.key,
        linkedKey || proposal.preview_href
          ? { proposal_key: proposal.key }
          : { analysis_key: proposal.key },
        indices,
      );
      if (linkedProposal) linkedProposal.close();
      else setProposalOpen(false);
      toastManager.add({ title: "所选规划已应用", type: "success" });
      onChange();
    } catch (error) {
      toastManager.add({
        title: "暂时无法应用规划",
        description: error instanceof Error ? error.message : undefined,
        type: "error",
      });
      onChange();
    } finally {
      setBusy(false);
    }
  }

  function reset(width: number, height: number) {
    const view = viewport.current;
    setZoom(
      view ? Math.max(0.2, Math.min(1, view.clientWidth / width, view.clientHeight / height)) : 1,
    );
    setFocusChain(false);
    viewport.current?.scrollTo({ top: 0, left: 0 });
  }

  function drawFlow(levels: SequenceLevel[], independent: boolean) {
    const drawKeys = otherEdges ? keys : levels.flatMap((l) => l.keys);
    const included = new Set(drawKeys);
    const drawEdges = shown.filter((e) => included.has(e.from) && included.has(e.to));
    const layout = place(drawKeys, drawEdges);
    const { redundant, positions } = layout;
    let { height, width } = layout;
    if (!otherEdges) {
      levels.forEach((level, col) =>
        level.keys.forEach((k, row) => {
          positions.set(k, {
            x: CARD.margin + (independent ? row % 3 : col) * CARD.column,
            y: 78 + (independent ? Math.floor(row / 3) : row) * CARD.row,
          });
        }),
      );
      width = Math.max(550, ...[...positions.values()].map((p) => p.x + CARD.column));
      height = Math.max(360, ...[...positions.values()].map((p) => p.y + CARD.row));
    }
    return (
      <div className="dependency-window">
        <div className="dependency-controls">
          <button
            type="button"
            className="icon-button"
            aria-label="缩小"
            onClick={() => setZoom(Math.max(0.5, zoom - 0.15))}
          >
            <Minus size={16} />
          </button>
          <span>{Math.round(zoom * 100)}%</span>
          <button
            type="button"
            className="icon-button"
            aria-label="放大"
            onClick={() => setZoom(Math.min(1.6, zoom + 0.15))}
          >
            <Plus size={16} />
          </button>
          <button
            type="button"
            className="icon-button"
            aria-label="回到全图"
            onClick={() => reset(width, height)}
          >
            <Focus size={16} />
          </button>
          {!draft && (
            <label>
              <input
                type="checkbox"
                checked={otherEdges}
                onChange={(event) => setOtherEdges(event.target.checked)}
              />{" "}
              全项目关联
            </label>
          )}
        </div>
        <div
          className="dependency-viewport"
          ref={viewport}
          tabIndex={0}
          aria-label="可平移的任务图"
          onWheel={(event) => {
            if (event.ctrlKey || event.metaKey)
              setZoom((value) => Math.max(0.5, Math.min(1.6, value - event.deltaY / 600)));
          }}
          onPointerDown={(event) => {
            if (event.button !== 0 || (event.target as HTMLElement).closest("button")) return;
            drag.current = {
              x: event.clientX,
              y: event.clientY,
              left: event.currentTarget.scrollLeft,
              top: event.currentTarget.scrollTop,
            };
            event.currentTarget.setPointerCapture(event.pointerId);
          }}
          onPointerMove={(event) => {
            if (drag.current)
              event.currentTarget.scrollTo(
                drag.current.left + drag.current.x - event.clientX,
                drag.current.top + drag.current.y - event.clientY,
              );
          }}
          onLostPointerCapture={() => {
            drag.current = null;
          }}
        >
          <div style={{ width: width * zoom, height: height * zoom, position: "relative" }}>
            <div className="dependency-map" style={{ width, height, transform: `scale(${zoom})` }}>
              {!otherEdges &&
                levels.map((level, i) => (
                  <strong
                    className="dependency-layer-label"
                    key={level.keys[0]}
                    style={{ left: CARD.margin + (independent ? 0 : i * CARD.column), top: 42 }}
                  >
                    {layerLabel(level, i, independent, crossGroupParents.size > 0)} ·{" "}
                    {level.keys.length} 项
                  </strong>
                ))}
              <svg width={width} height={height} aria-hidden>
                {drawEdges.map((edge) => {
                  if (
                    redundant.has(edge) &&
                    !edit &&
                    selected !== edge.to &&
                    selected !== edge.from
                  )
                    return null;
                  const from = positions.get(edge.from);
                  const to = positions.get(edge.to);
                  if (!from || !to) return null;
                  const x = from.x + CARD.width;
                  const y = from.y + CARD.height / 2;
                  const tx = to.x - 7;
                  const ty = to.y + CARD.height / 2;
                  const gap = Math.max(27, (tx - x) / 2);
                  const path = `M${x},${y} C${x + gap},${y} ${tx - gap},${ty} ${tx},${ty}`;
                  const complete = blocking(edge) && edge.decision === "satisfied";
                  return (
                    <g
                      key={`${edge.from}-${edge.to}-${edge.kind}`}
                      className={`${edge.kind} ${complete ? "complete" : ""} ${selected && edge.from !== selected && edge.to !== selected ? "muted" : ""}`}
                    >
                      {!draft && blocking(edge) && <title>{edgeStatus(edge)}</title>}
                      <path d={path} />
                      <path
                        className="dependency-arrow"
                        d={`M${tx - 5},${ty - 4} L${tx},${ty} L${tx - 5},${ty + 4}`}
                      />
                      {complete && (selected === edge.from || selected === edge.to) && (
                        <path d={path} pathLength="100" className="dependency-flow" />
                      )}
                    </g>
                  );
                })}
              </svg>
              {drawKeys.map((key) => {
                const position = positions.get(key);
                if (!position) return null;
                const task = tasks.get(key);
                const step = draftTasks.get(key);
                const meta = nodes[key];
                const crossGroupCount = crossGroupParents.get(key)?.size ?? 0;
                const parentCount = drawEdges.filter(
                  (e) => e.to === key && blocking(e) && !redundant.has(e),
                ).length;
                return (
                  <button
                    type="button"
                    key={key}
                    className="dependency-node"
                    style={{
                      left: position.x,
                      top: position.y,
                      width: CARD.width,
                      height: CARD.height,
                    }}
                    data-focus={meta?.focus ?? "implementation"}
                    data-frontier={frontier.has(key)}
                    data-draft={!!step}
                    aria-pressed={selected === key}
                    draggable={!!edit && !step}
                    onDragStart={(event) => event.dataTransfer.setData("text/plain", key)}
                    onDragOver={(event) => {
                      if (edit && meta?.editable) event.preventDefault();
                    }}
                    onDrop={(event) => {
                      event.preventDefault();
                      const from = event.dataTransfer.getData("text/plain");
                      if (edit && from !== key && tasks.has(from)) {
                        setSource(from);
                        setTarget(key);
                        setSelected(key);
                      }
                    }}
                    onClick={() => setSelected(key)}
                    onDoubleClick={() => {
                      if (task) onOpen(task);
                    }}
                  >
                    <span>
                      {parentCount > 1
                        ? "合流 · " + parentCount + " 项前置"
                        : taskFocus[meta?.focus ?? "implementation"]}
                      {task?.task_number && <small>{task.task_number}</small>}
                    </span>
                    <strong>{step?.title ?? (task ? titleFor(task) : "")}</strong>
                    <small>
                      {step ? "待提交" : task?.status_label}
                      {crossGroupCount > 0 && ` · 组外前置 ${crossGroupCount} 项`}
                    </small>
                  </button>
                );
              })}
            </div>
          </div>
        </div>
      </div>
    );
  }

  return (
    <section className="dependency-graph" aria-label={draft ? "计划关联预览" : "任务关联画板"}>
      <div className="dependency-heading">
        <GitBranch size={18} aria-hidden />
        <div>
          <h2>{draft?.plan.title ?? "任务关联"}</h2>
          <p>
            {draft
              ? "计划预览"
              : `${keys.length} 项任务 · ${blockingLinks.filter((edge) => shownKeys.has(edge.to)).length} 条前置`}
          </p>
        </div>
      </div>
      <div className="dependency-toolbar">
        <div className="segmented" role="group" aria-label="关联视图">
          {(["sequence", "flow"] as const).map((v) => (
            <button key={v} type="button" aria-pressed={mode === v} onClick={() => setMode(v)}>
              {{ sequence: "逻辑顺序", flow: "连线图" }[v]}
            </button>
          ))}
        </div>
        {!draftKey && (linkedProposal || latest || (canOperate && graph.revision)) && (
          <div className="dependency-actions">
            {canOperate && graph.revision && (
              <Popover open={analysisOpen} onOpenChange={setAnalysisOpen}>
                <PopoverTrigger
                  render={
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={busy || !!edit || pendingAnalysis}
                    />
                  }
                >
                  <BrainCircuit aria-hidden="true" />
                  AI 重新梳理
                </PopoverTrigger>
                <PopoverPopup align="end" width="lg" initialFocus>
                  <form
                    className="grid gap-3"
                    onSubmit={(event) => {
                      event.preventDefault();
                      void analyze();
                    }}
                  >
                    <PopoverTitle>AI 重新梳理</PopoverTitle>
                    <label className="grid gap-1.5 text-sm">
                      按什么目标重新梳理？（可选）
                      <Textarea
                        rows={3}
                        maxLength={1600}
                        value={analysisGoal}
                        disabled={busy}
                        onChange={(event) => setAnalysisGoal(event.target.value)}
                      />
                    </label>
                    <div className="flex justify-end">
                      <Button type="submit" size="sm" disabled={busy || !!edit || pendingAnalysis}>
                        开始分析
                      </Button>
                    </div>
                  </form>
                </PopoverPopup>
              </Popover>
            )}
            {linkedProposal && !proposal && (
              <div
                className="flex items-center gap-2 text-sm"
                role={proposal === null ? "alert" : "status"}
              >
                {proposal === null ? "暂时无法打开看板变更提案。" : "正在加载看板变更提案…"}
                <Button size="xs-pill" variant="secondary" onClick={linkedProposal.close}>
                  返回看板
                </Button>
              </div>
            )}
            {proposal && (
              <AnalysisResultsDialog
                key={proposal.key}
                open={Boolean(linkedProposal) || proposalOpen}
                onOpenChange={(open) => {
                  if (linkedProposal && !open) linkedProposal.close();
                  else setProposalOpen(open);
                }}
                direct={Boolean(linkedProposal)}
                analysis={proposal}
                history={linkedProposal ? [] : history}
                environmentId={environmentId}
                revision={graph.revision}
                pending={Boolean(pendingAnalysis)}
                cardName={cardName}
                canApply={canOperate && !busy && !edit}
                applying={busy}
                onApply={applyProposal}
              />
            )}
            {canOperate &&
              graph.revision &&
              (edit ? (
                <>
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    onClick={() => setEdit(undefined)}
                    disabled={busy}
                  >
                    取消
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    onClick={() => void save()}
                    disabled={busy || !edit.changes.length}
                  >
                    保存调整
                  </Button>
                </>
              ) : (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => {
                    setEdit({ revision: graph.revision, key: newRequestId(), changes: [] });
                  }}
                >
                  调整前置
                </Button>
              ))}
          </div>
        )}
      </div>
      {draftKey && !draft && (
        <div className="dependency-notice" role="status">
          {draftReadFailed ? "暂时无法读取该需求草稿" : "正在读取草稿…"}
        </div>
      )}
      {draft && (
        <div className="dependency-notice">
          {draft.plan.architecture && <p>{draft.plan.architecture}</p>}
          {draft.plan.issues.map((issue) => (
            <p key={issue}>{issue}</p>
          ))}
          {draft.plan.warnings?.map((warning) => (
            <p key={warning}>待核对 · {warning}</p>
          ))}
          {preview && (
            <details>
              <summary>计划并行预检</summary>
              <p>
                项目并发上限 {preview.project_limit} · 当前占用 {preview.occupied}
              </p>
              {preview.conditional_on_external_inputs && <p>以下预检以外部前置均满足为条件。</p>}
              <p>计划内首批可同时开工 · {preview.first_wave.map(planName).join("、") || "无"}</p>
              {preview.topological_pairs.map(({ nodes: [left, right], paths, waits }) => (
                <p key={left + ":" + right}>
                  {planName(left)}、{planName(right)} ·{" "}
                  {waits.length ? waits.map((code) => waitLabels[code]).join("、") : "可并行"}
                  {paths.length > 0 &&
                    " · " + paths.map(([a, b]) => (a === b ? a : a + " ↔ " + b)).join("、")}
                </p>
              ))}
              {Object.entries(preview.queued).map(([key, { waits, overlaps }]) => (
                <p key={key}>
                  {planName(key)}首批排队 · {waits.map((code) => waitLabels[code]).join("、")}
                  {overlaps.map(
                    ({ node, paths }) =>
                      " · " + planName(node) + " " + paths.map(([, path]) => path).join("、"),
                  )}
                </p>
              ))}
            </details>
          )}
          <p>
            {draft.receipt ? (
              <a href={`#/projects/${slug}/${draft.receipt.task_key}`}>查看已提交任务</a>
            ) : draft.plan.can_confirm && canOperate && draft.version === draft.current_version ? (
              <Button type="button" size="sm" disabled={busy} onClick={() => void confirmDraft()}>
                确认计划并执行
              </Button>
            ) : draft.plan.can_confirm ? (
              "计划可提交，等待有权限的操作者确认。"
            ) : (
              "请回会话补全计划。"
            )}
          </p>
        </div>
      )}
      {edit && (
        <form
          className="dependency-edit"
          onSubmit={(event) => {
            event.preventDefault();
            if (source && target && source !== target && reason.trim()) {
              stage({
                op: "add",
                from: source,
                to: target,
                reason: reason.trim(),
                input: requiredInput,
              });
              setSelected(target);
              setReason("");
            }
          }}
        >
          <div className="dependency-select">
            <span>前置任务</span>
            <SelectMenu
              label="前置任务"
              value={source}
              onChange={setSource}
              options={[
                { value: "", label: "选择任务" },
                ...Array.from(tasks.keys(), (key) => ({ value: key, label: cardName(key) })),
              ]}
            />
          </div>
          <ArrowRight size={16} aria-hidden />
          <div className="dependency-select">
            <span>后续任务</span>
            <SelectMenu
              label="后续任务"
              value={target}
              onChange={setTarget}
              options={[
                { value: "", label: "选择任务" },
                ...[...tasks.keys()]
                  .filter((key) => nodes[key]?.editable && key !== source)
                  .map((key) => ({ value: key, label: cardName(key) })),
              ]}
            />
          </div>
          <div className="dependency-select">
            <span>依赖内容</span>
            <SelectMenu
              label="依赖内容"
              value={requiredInput}
              onChange={setRequiredInput}
              options={[
                { value: "delivery", label: "已交付的产物" },
                { value: "behavior", label: "已通过验收的业务行为" },
              ]}
            />
          </div>
          <label className="dependency-reason">
            开工所需产物
            <input
              value={reason}
              maxLength={350}
              onChange={(event) => setReason(event.target.value)}
              placeholder="例如：已确认的事件字段约定"
            />
          </label>
          <button
            className="outline-button"
            disabled={!source || !target || source === target || !reason.trim()}
            type="submit"
          >
            加入草稿
          </button>
        </form>
      )}
      {!draftKey && (
        <div className="dependency-toolbar" role="group" aria-label="任务筛选">
          <SelectMenu
            label="分组"
            value={currentGroup?.value ?? ""}
            onChange={setGroup}
            options={[
              {
                value: "",
                label: `${hideDone ? "全部活跃任务" : "全部任务"} (${eligible.length})`,
              },
              ...groups.map((entry) => ({
                value: entry.value,
                label: `${entry.label} (${entry.keys.length})`,
              })),
            ]}
          />
          <label className="flex items-center gap-2 text-sm">
            <Checkbox checked={hideDone} onCheckedChange={setHideDone} />
            隐藏已完成
          </label>
        </div>
      )}
      <div className="dependency-body">
        <TaskSequence
          renderFlow={mode === "flow" ? drawFlow : undefined}
          keys={keys}
          links={links}
          crossGroupParents={crossGroupParents}
          nodes={nodes}
          status={(k) => tasks.get(k)?.status_label ?? "草稿"}
          select={setSelected}
          selected={selected}
          title={(k) =>
            draftTasks.get(k)?.title ?? (tasks.has(k) ? titleFor(tasks.get(k)!) : cardName(k))
          }
          number={(k) =>
            tasks.get(k)?.task_number ||
            tasks.get(k)?.linear_identifier ||
            draftTasks.get(k)?.title ||
            (shownKeys.has(k) ? String(keys.indexOf(k) + 1) : cardName(k))
          }
        />
        {(node || selectedTask) && (
          <aside className="dependency-inspector" aria-label="任务关联详情">
            <header className="dependency-inspector-header">
              <div className="dependency-inspector-title">
                <span>{node ? taskFocus[node.focus] : "任务"}</span>
                <h3>{cardName(selected)}</h3>
              </div>
              <Button
                type="button"
                variant="ghost"
                size="icon-sm"
                aria-label="关闭前置详情"
                onClick={() => {
                  setSelected("");
                  setFocusChain(false);
                }}
              >
                <X aria-hidden="true" />
              </Button>
            </header>
            {node?.artifact && <p>{node.artifact}</p>}
            {node?.architecture && (
              <details>
                <summary>实施思路</summary>
                <p>{node.architecture}</p>
              </details>
            )}
            {!!node?.scope.length && <p className="dependency-paths">{node.scope.join(" · ")}</p>}
            {draftTasks.get(selected)?.checks.map((check) => (
              <p key={check.id}>
                {check.id} · 验收期望 {String(check.expected)}
              </p>
            ))}
            {selectedTask && (
              <button className="outline-button" type="button" onClick={() => onOpen(selectedTask)}>
                打开任务
              </button>
            )}
            {!draft && (
              <button
                type="button"
                className="text-button"
                onClick={() => setFocusChain(!focusChain)}
              >
                {focusChain ? "显示全图" : "聚焦上下游"}
              </button>
            )}
            {edit && node && (
              <div className="dependency-focus dependency-select">
                <span>任务类型</span>
                <SelectMenu
                  label="任务类型"
                  value={node.focus}
                  onChange={(value) => stage({ op: "focus", to: selected, focus: value })}
                  options={Object.entries(taskFocus).map(([value, label]) => ({
                    value: value as TaskFocus,
                    label,
                  }))}
                />
              </div>
            )}
            {edit && node && (
              <label className="dependency-focus">
                <span>
                  <input
                    type="checkbox"
                    checked={!!node.optional}
                    onChange={(e) =>
                      stage({ op: "optional", to: selected, value: e.target.checked })
                    }
                  />{" "}
                  项目可选项
                </span>
              </label>
            )}
            <h4>
              <ArrowLeft size={14} aria-hidden /> 前置 {satisfied}/{incoming.length}
            </h4>
            {incoming.length ? (
              incoming.map((edge) => {
                const crossGroup = crossGroupParents.get(selected)?.has(edge.from);
                const prerequisite = tasks.get(edge.from);
                return (
                  <div className="dependency-relation" key={edge.from + edge.kind}>
                    <button
                      type="button"
                      className="text-button"
                      disabled={!shownKeys.has(edge.from) && !prerequisite}
                      onClick={() => {
                        if (!shownKeys.has(edge.from) && prerequisite) onOpen(prerequisite);
                        else setSelected(edge.from);
                      }}
                    >
                      {cardName(edge.from)}
                    </button>
                    <span>
                      {crossGroup && `组外前置（${groupName(edge.from) || "未分组"}） · `}
                      {edge.reason ||
                        (edge.kind === "contract_then_parallel" ? "接口约定" : "未登记前置产物")}
                      {!draft && <> · {edgeStatus(edge)}</>}
                    </span>
                    {edit && node?.editable && edge.kind === "hard_blocks" && (
                      <button
                        className="text-button"
                        onClick={() => stage({ op: "remove", from: edge.from, to: edge.to })}
                      >
                        移除
                      </button>
                    )}
                  </div>
                );
              })
            ) : (
              <p>没有前置任务</p>
            )}
            <h4>
              <ArrowRight size={14} aria-hidden /> 后续 {outgoing.length}
            </h4>
            {outgoing.map((edge) => (
              <div className="dependency-relation" key={edge.to + edge.kind}>
                <button type="button" className="text-button" onClick={() => setSelected(edge.to)}>
                  {cardName(edge.to)}
                </button>
                <span>
                  {edge.reason ? edge.reason + " · " : ""}
                  {!draft && edgeStatus(edge)}
                </span>
              </div>
            ))}
          </aside>
        )}
      </div>
    </section>
  );
}
