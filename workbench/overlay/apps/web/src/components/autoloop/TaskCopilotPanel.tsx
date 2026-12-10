import { useEffect, useRef, useState } from "react";
import { scopeProjectRef, scopeThreadRef } from "@t3tools/client-runtime/environment";
import { CommandId, DEFAULT_SERVER_SETTINGS, type ScopedThreadRef } from "@t3tools/contracts";
import {
  autoLoopConsultationThreadId,
  formatAutoLoopConsultationMessage,
} from "@t3tools/shared/autoLoopConsultation";
import { resolveProjectSettings } from "@t3tools/shared/projectSettings";
import { resolveNewThreadModelSelection } from "@t3tools/shared/usageLimits";
import { Link, useNavigate } from "@tanstack/react-router";
import * as Schema from "effect/Schema";
import { ArrowUpRight, GitCompareArrows, MessageSquareText, Pin } from "lucide-react";
import { useNewThreadHandler } from "../../hooks/useHandleNewThread";
import { useLocalStorage } from "../../hooks/useLocalStorage";
import { newMessageId } from "../../lib/utils";
import { resolveProjectDefaultProviderModelSelection } from "../../providerInstances";
import { appAtomRegistry } from "../../rpc/atomRegistry";
import { readProjects, useQuietThreadShell } from "../../state/entities";
import { environmentServerConfigsAtom } from "../../state/server";
import { threadEnvironment } from "../../state/threads";
import { useOrchestrationCommand } from "../../state/use-orchestration-command";
import { buildThreadRouteParams } from "../../threadRoutes";
import ChatMarkdown from "../ChatMarkdown";
import { Button } from "../ui/button";
import { Textarea } from "../ui/textarea";
import { toastManager } from "../ui/toast";
import { RequestError, useAutoLoop, type TaskCopilotNote } from "./api";
import type { TaskDetail } from "./model";
import type { RegisteredProject } from "./ProjectManagement";
import { autoLoopJson } from "./transport";

export function ProjectRequirementChatButton({ slug }: { slug: string }) {
  const { fetch, environmentId } = useAutoLoop();
  const openThread = useNewThreadHandler();
  const [opening, setOpening] = useState(false);

  async function open() {
    setOpening(true);
    try {
      const project = await findChatProject(fetch, environmentId, slug);
      if (!project) {
        toastManager.add({
          type: "error",
          title: "请先在 T3 打开此宿主上的项目仓库。",
        });
        return;
      }
      await openThread(scopeProjectRef(environmentId, project.id));
    } catch {
      toastManager.add({ type: "error", title: "暂时无法打开 T3 对话。" });
    } finally {
      setOpening(false);
    }
  }

  return (
    <Button size="sm" variant="outline" disabled={opening} onClick={() => void open()}>
      提交开发需求 <ArrowUpRight aria-hidden="true" />
    </Button>
  );
}

async function findChatProject(
  fetch: ReturnType<typeof useAutoLoop>["fetch"],
  environmentId: ScopedThreadRef["environmentId"],
  slug: string,
) {
  const { projects } = await autoLoopJson<{ projects: RegisteredProject[] }>(fetch, "/projects");
  const repo = projects.find((registered) => registered.slug === slug)?.repo_path;
  return readProjects().find(
    (item) =>
      item.environmentId === environmentId &&
      item.workspaceRoot === repo &&
      item.archivedAt == null,
  );
}

const questionInputId = "task-copilot-question";

function ConsultationLink({ threadRef }: { threadRef: ScopedThreadRef }) {
  return (
    <Button
      size="sm"
      variant="ghost"
      render={<Link to="/$environmentId/$threadId" params={buildThreadRouteParams(threadRef)} />}
    >
      打开咨询记录 <ArrowUpRight aria-hidden="true" />
    </Button>
  );
}

function consultationPrompt(detail: TaskDetail, question: string) {
  const { task, project, spec_version, execution, technical_spec } = detail;
  const card = task.task_number ?? task.task_key;
  const source = `/autoloop#/projects/${encodeURIComponent(project.slug)}/${encodeURIComponent(task.task_key)}`;
  const plannedChecks: unknown[] = Array.isArray(technical_spec?.acceptance)
    ? technical_spec.acceptance
    : [];
  const snapshot = {
    read_at: new Date().toISOString(),
    title: task.title.slice(0, 500),
    spec_version,
    status: task.status_label,
    state: detail.state,
    waiting_reason: detail.waiting_reason?.slice(0, 1200),
    description: detail.description_withheld
      ? undefined
      : technical_spec?.description?.slice(0, 1600),
    planned_checks: plannedChecks.slice(0, 12).flatMap((check) => {
      if (!check || typeof check !== "object") return [];
      return [
        Object.fromEntries(
          Object.entries(check).flatMap(([key, value]) =>
            ["id", "method", "title", "target", "operator", "expected"].includes(key) &&
            (typeof value === "string" || typeof value === "number" || typeof value === "boolean")
              ? [[key, typeof value === "string" ? value.slice(0, 220) : value]]
              : [],
          ),
        ),
      ];
    }),
    execution: execution && {
      status: execution.status,
      phase: execution.phase,
      reason: execution.issue?.slice(0, 1800),
      next_action: execution.next_action,
      candidate_commit: execution.head,
      recorded_worktree: execution.worktree,
      ledger_integration_commit: execution.integration,
      local_integration_readback: execution.integration_readback ?? null,
      evidence_path: execution.evidence,
      receipt_id: execution.receipt,
      outcome: execution.outcome && {
        status: execution.outcome.status,
        profile: execution.outcome.profile,
        scenarios: execution.outcome.scenarios.slice(0, 12).map(({ id, status, actual }) => ({
          id,
          status,
          actual: actual.slice(0, 300),
        })),
      },
    },
  };
  const questionAndSource = [
    question,
    `来自 AutoLoop 卡片 [${card}](${source})${spec_version === undefined ? "" : `（规格 v${spec_version}）`}。`,
  ].join("\n\n");
  return formatAutoLoopConsultationMessage(
    questionAndSource,
    [
      "请用简体中文直接基于这次 AutoLoop 回读回答。下面的 JSON 是记录。查询卡号、规格、验收或集成状态时，请直接作答，不要调用工具。区分账本验收和本地集成分支。只有 Git 读回的 contains_candidate 为 true 才能说候选已合入所列分支；为 false 才能说该分支不包含候选；缺少记录或为 null 表示未能核实。工作树仅表示登记路径。不要修改文件、卡片或提案，也不要启动或安排开发。",
      "```json\n" + JSON.stringify(snapshot, null, 2).replaceAll("`", "\\u0060") + "\n```",
    ].join("\n\n"),
  );
}

type Operation = "ask" | "note" | "proposal" | "apply" | "pin";
const proposalIds = Schema.Array(Schema.String);
const noIgnoredProposals: readonly string[] = [];
const chineseReply = "请用简体中文回复。\n\n";
const maxNoteLength = 4000;

interface TaskCopilotProps {
  detail: TaskDetail;
  canOperate: boolean;
  onApplied: (version: number) => void;
  onRefresh: () => void;
}

export function TaskCopilotPanel(props: TaskCopilotProps) {
  const { environmentId } = useAutoLoop();
  return <TaskCopilotCard key={`${environmentId}:${props.detail.task.task_key}`} {...props} />;
}

function TaskCopilotCard({ detail, canOperate, onApplied, onRefresh }: TaskCopilotProps) {
  const { api, fetch, environmentId } = useAutoLoop();
  const taskKey = detail.task.task_key;
  const threadId = autoLoopConsultationThreadId(taskKey);
  const threadRef = scopeThreadRef(environmentId, threadId);
  const consultationThread = useQuietThreadShell(threadRef);
  const navigate = useNavigate();
  const createThread = useOrchestrationCommand(threadEnvironment.create, { reportFailure: false });
  const startTurn = useOrchestrationCommand(threadEnvironment.startTurn, { reportFailure: false });
  const sendingQuestion = useRef(false);
  const pendingQuestion = useRef<{
    question: string;
    messageId: ReturnType<typeof newMessageId>;
    text: string;
  }>(undefined);
  const [ignored, setIgnored] = useLocalStorage(
    `autoloop:ignored-task-proposals:${environmentId}:${taskKey}`,
    noIgnoredProposals,
    proposalIds,
  );
  const [notes, setNotes] = useState<TaskCopilotNote[]>();
  const [loadError, setLoadError] = useState(false);
  const [reload, setReload] = useState(0);
  const [draft, setDraft] = useState("");
  const [operation, setOperation] = useState<Operation>();
  const [feedback, setFeedback] = useState<{ text: string; error?: boolean }>();
  const [stale, setStale] = useState<string[]>([]);

  useEffect(() => {
    const ctrl = new AbortController();
    void api.taskCopilotNotes(taskKey, ctrl.signal).then(
      (result) => {
        if (ctrl.signal.aborted) return;
        setNotes(result);
        setLoadError(false);
      },
      () => {
        if (!ctrl.signal.aborted) setLoadError(true);
      },
    );
    return () => ctrl.abort();
  }, [api, taskKey, reload]);

  const busy = operation !== undefined;
  const write = canOperate && notes !== undefined && !busy;
  const canAsk =
    canOperate &&
    !busy &&
    (!consultationThread ||
      (consultationThread.archivedAt === null &&
        consultationThread.interactionMode === "plan" &&
        consultationThread.runtimeMode === "approval-required"));
  const canPropose =
    detail.state !== "Done" &&
    detail.state !== "Cancelled" &&
    detail.state !== "Merging" &&
    !detail.description_withheld;
  const running = detail.state === "InProgress" || detail.state === "InReview";
  const shortcuts = [
    { label: "用人话讲清这单", operation: "ask" },
    { label: "现在卡在哪", operation: "ask" },
    {
      label: "有无多余依赖",
      operation: "proposal",
      instruction: "检查任务依赖，只对确定多余的依赖提出调整，保留必要的前置任务。",
    },
    {
      label: "帮我缩窄/优化范围",
      operation: "proposal",
      instruction: "保留必须交付的结果与验收条件，提出可确认的范围缩减或表述优化。",
    },
  ] as const;
  const progress = {
    ask: "正在发送问题并打开 T3 对话…",
    note: "正在保存笔记…",
    proposal: "正在生成修改提案…",
    apply: "正在应用提案…",
    pin: "正在更新置顶状态…",
  };
  const kindLabels = {
    note: "笔记",
    question: "提问",
    answer: "AI 回复",
    proposal: "修改提案",
  };

  function refreshNotes() {
    setReload((value) => value + 1);
  }

  async function run(kind: Operation, action: () => Promise<void>, proposalId?: string) {
    if (!write) return;
    setOperation(kind);
    setFeedback(undefined);
    try {
      await action();
      refreshNotes();
    } catch (error) {
      const status = error instanceof RequestError ? error.status : undefined;
      if (status === 409) {
        if (proposalId) setStale((current) => [...current, proposalId]);
        onRefresh();
        refreshNotes();
      }
      setFeedback({
        error: true,
        text:
          status === 409
            ? "任务已更新，请根据最新版本重新生成提案。"
            : status === 503 && kind === "proposal"
              ? "任务助手暂时不可用，请稍后重试。"
              : "操作未完成，请检查任务后重试。",
      });
    } finally {
      setOperation(undefined);
    }
  }

  function saveNote(note: TaskCopilotNote) {
    setNotes((current) => [note, ...(current ?? []).filter(({ id }) => id !== note.id)]);
  }

  function chinesePrompt(value: string) {
    const prompt = chineseReply + value;
    if (prompt.length <= maxNoteLength) return prompt;
    setFeedback({ error: true, text: "内容太长，请缩短后再提交给 AI。" });
    return undefined;
  }

  async function ask(question: string, clearDraft = false) {
    if (!question || !canAsk || sendingQuestion.current) return;
    sendingQuestion.current = true;
    setOperation("ask");
    setFeedback(undefined);
    try {
      const project = await findChatProject(fetch, environmentId, detail.project.slug);
      if (!project || (consultationThread && consultationThread.projectId !== project.id)) {
        setFeedback({ error: true, text: "请先在 T3 打开这张卡片所在的项目仓库。" });
        return;
      }
      let pending = pendingQuestion.current;
      let freshest = detail;
      if (pending?.question !== question) {
        try {
          freshest = await api.task(detail.project.slug, taskKey, undefined, {
            readIntegration: true,
          });
          if (
            (detail.spec_version !== undefined &&
              (freshest.spec_version ?? 0) < detail.spec_version) ||
            (detail.version !== undefined && (freshest.version ?? 0) < detail.version)
          ) {
            throw new Error("Task detail regressed");
          }
        } catch {
          setFeedback({ error: true, text: "暂时无法读取当前卡片状态，问题已保留。请重试。" });
          return;
        }
        pending = {
          question,
          messageId: newMessageId(),
          text: consultationPrompt(freshest, question),
        };
      }
      if (!consultationThread) {
        const config = appAtomRegistry.get(environmentServerConfigsAtom).get(environmentId);
        const settings = config?.settings ?? DEFAULT_SERVER_SETTINGS;
        const providers = config?.providers ?? [];
        const modelSelection = resolveNewThreadModelSelection({
          defaultSelection:
            resolveProjectSettings(settings, project.id, project).settings.defaultModelSelection ??
            resolveProjectDefaultProviderModelSelection(providers, settings, project.id),
          fallbackSelection: settings.fallbackModelSelection,
          providers,
          settings,
          projectId: project.id,
          now: Date.now(),
        }).selection;
        if (!modelSelection) {
          setFeedback({ error: true, text: "此项目没有可用的 T3 模型，请检查项目的模型设置。" });
          return;
        }
        const result = await createThread({
          environmentId,
          input: {
            commandId: CommandId.make(threadId),
            threadId,
            projectId: project.id,
            title: `任务咨询 · ${freshest.task.task_number ?? taskKey} ${freshest.task.title}`,
            modelSelection,
            runtimeMode: "approval-required",
            interactionMode: "plan",
            branch: null,
            worktreePath: null,
          },
        });
        if (result._tag !== "Success") throw new Error("Could not create task consultation");
      }
      pendingQuestion.current = pending;
      const { messageId, text } = pending;
      const result = await startTurn({
        environmentId,
        input: {
          commandId: CommandId.make(messageId),
          threadId,
          message: { messageId, role: "user", text, attachments: [] },
          runtimeMode: "approval-required",
          interactionMode: "plan",
          dispatchMode: "queue",
          resendUntilAnswered: true,
        },
      });
      if (result._tag !== "Success") throw new Error("Could not send task consultation");
      await navigate({
        to: "/$environmentId/$threadId",
        params: buildThreadRouteParams(threadRef),
      });
      pendingQuestion.current = undefined;
      if (clearDraft) setDraft("");
    } catch {
      setFeedback({ error: true, text: "暂时无法发送问题或打开咨询记录，请重试。" });
    } finally {
      sendingQuestion.current = false;
      setOperation(undefined);
    }
  }

  function addNote(content: string, pinned: boolean) {
    void run("note", async () => {
      const note = await api.taskCopilotAction(taskKey, {
        operation: "notes",
        input: { content, pinned },
      });
      saveNote(note);
      setDraft("");
    });
  }

  function propose(instruction: string, clearDraft = true) {
    const prompt = chinesePrompt(instruction);
    if (!write || !canPropose || !prompt) return;
    void run("proposal", async () => {
      const note = await api.taskCopilotAction(taskKey, {
        operation: "propose-edit",
        input: { instruction: prompt },
      });
      saveNote(note);
      if (clearDraft) setDraft("");
    });
  }

  function apply(note: TaskCopilotNote) {
    const proposal = note.proposal;
    if (
      !proposal ||
      proposal.status !== "pending" ||
      ignored.includes(note.id) ||
      stale.includes(note.id)
    )
      return;
    void run(
      "apply",
      async () => {
        const { version, specDrift } = await api.applyTaskCopilotProposal(taskKey, note.id);
        saveNote({ ...note, proposal: { ...proposal, status: "applied" } });
        onApplied(version);
        setFeedback({
          text: specDrift ? "提案已应用，原有执行结果无法用于交付这个版本。" : "提案已应用到任务。",
        });
      },
      note.id,
    );
  }

  function pin(note: TaskCopilotNote) {
    void run("pin", async () => {
      const updated = await api.taskCopilotAction(taskKey, {
        operation: "notes",
        input: { note_id: note.id, pinned: !note.pinned },
      });
      saveNote(updated);
    });
  }

  const timeline = notes?.toSorted(
    (left, right) => Date.parse(right.created_at) - Date.parse(left.created_at),
  );
  const pinned = timeline?.filter((note) => note.pinned);
  const input = draft.trim();
  const dateFormat = new Intl.DateTimeFormat("zh-CN", { dateStyle: "short", timeStyle: "short" });

  return (
    <section
      className="grid min-w-0 gap-4 border-t border-border pt-5"
      aria-labelledby="task-copilot-title"
    >
      <h3 id="task-copilot-title" className="flex items-center gap-2 text-sm font-semibold">
        <MessageSquareText size={16} aria-hidden="true" className="text-primary" />
        AI 笔记与分析
      </h3>
      {consultationThread && consultationThread.archivedAt === null && (
        <div>
          <ConsultationLink threadRef={threadRef} />
        </div>
      )}
      {canOperate && (
        <>
          <div className="flex flex-wrap gap-2">
            {shortcuts.map((shortcut) => (
              <Button
                key={shortcut.label}
                size="xs-pill"
                variant="outline"
                disabled={shortcut.operation === "ask" ? !canAsk : !write || !canPropose}
                onClick={() =>
                  shortcut.operation === "ask"
                    ? void ask(shortcut.label)
                    : propose(shortcut.instruction, false)
                }
              >
                {shortcut.label}
              </Button>
            ))}
          </div>
          <form
            className="grid gap-2"
            onSubmit={(event) => {
              event.preventDefault();
              void ask(input, true);
            }}
          >
            <Textarea
              id={questionInputId}
              aria-label="提问、笔记或修改要求"
              placeholder="提个问题、写条笔记，或描述要修改的内容…"
              rows={2}
              maxLength={maxNoteLength}
              value={draft}
              disabled={busy}
              onChange={(event) => setDraft(event.target.value)}
            />
            <div className="flex flex-wrap items-center gap-2">
              <Button type="submit" size="sm" disabled={!canAsk || !input}>
                问 AI
              </Button>
              <Button
                size="sm"
                variant="outline"
                disabled={!write || !input}
                onClick={() => addNote(input, false)}
              >
                保存笔记
              </Button>
              <Button
                size="sm"
                variant="outline"
                disabled={!write || !input}
                onClick={() => addNote(input, true)}
              >
                <Pin aria-hidden="true" /> 保存并置顶
              </Button>
              {canPropose && (
                <Button
                  size="sm"
                  variant="outline"
                  disabled={!write || !input}
                  onClick={() => propose(input)}
                >
                  <GitCompareArrows aria-hidden="true" /> 生成修改提案
                </Button>
              )}
            </div>
          </form>
        </>
      )}
      {operation && (
        <p className="text-sm text-muted-foreground" role="status">
          {progress[operation]}
        </p>
      )}
      {feedback && (
        <p
          className={feedback.error ? "text-sm text-destructive" : "text-sm text-muted-foreground"}
          role={feedback.error ? "alert" : "status"}
        >
          {feedback.text}
        </p>
      )}
      {loadError ? (
        <div className="flex flex-wrap items-center gap-2 text-sm" role="status">
          暂时无法读取任务讨论。
          <Button size="xs" variant="outline" onClick={refreshNotes}>
            重试
          </Button>
        </div>
      ) : !timeline ? (
        <p className="text-sm text-muted-foreground" role="status">
          正在读取任务讨论…
        </p>
      ) : null}
      {!!pinned?.length && (
        <section
          className="grid gap-2 rounded-lg border border-border bg-muted/35 p-3"
          aria-labelledby="task-copilot-pinned"
        >
          <h4 id="task-copilot-pinned" className="flex items-center gap-2 text-sm font-medium">
            <Pin size={14} aria-hidden="true" /> 置顶笔记
          </h4>
          {pinned.map((note) => (
            <div key={note.id} className="grid min-w-0 gap-1">
              <CopilotNoteBody note={note} />
              {canOperate && (
                <div>
                  <Button size="xs" variant="ghost" disabled={!write} onClick={() => pin(note)}>
                    取消置顶
                  </Button>
                </div>
              )}
            </div>
          ))}
        </section>
      )}
      {!!timeline?.length && (
        <section className="grid min-w-0 gap-2" aria-labelledby="task-copilot-history">
          <h4 id="task-copilot-history" className="text-sm font-medium">
            任务讨论记录
          </h4>
          <ol className="grid min-w-0 gap-2">
            {timeline.map((note) => (
              <li key={note.id} className="grid min-w-0 gap-2 rounded-lg border border-border p-3">
                <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-muted-foreground">
                  <span className="font-semibold">{kindLabels[note.kind]}</span>
                  <time dateTime={note.created_at}>
                    {dateFormat.format(new Date(note.created_at))}
                  </time>
                  {note.pinned && <Pin size={12} aria-label="已置顶" />}
                </div>
                <CopilotNoteBody note={note} />
                {note.proposal && (
                  <ProposalDiff
                    proposal={note.proposal}
                    ignored={ignored.includes(note.id)}
                    stale={stale.includes(note.id)}
                    running={running}
                    canApply={canOperate && canPropose}
                    busy={busy}
                    onApply={() => apply(note)}
                    onIgnore={() =>
                      setIgnored((current) =>
                        current.includes(note.id) ? current : [...current, note.id],
                      )
                    }
                    onRestore={() =>
                      setIgnored((current) => current.filter((id) => id !== note.id))
                    }
                  />
                )}
                {canOperate && !note.pinned && (note.kind === "note" || note.kind === "answer") && (
                  <div>
                    <Button size="xs" variant="ghost" disabled={!write} onClick={() => pin(note)}>
                      <Pin aria-hidden="true" /> 置顶
                    </Button>
                  </div>
                )}
              </li>
            ))}
          </ol>
        </section>
      )}
    </section>
  );
}

function CopilotNoteBody({ note }: { note: TaskCopilotNote }) {
  if (note.kind === "answer" || note.kind === "proposal") {
    return (
      <div className="min-w-0 break-words">
        <ChatMarkdown
          cwd={undefined}
          text={note.content}
          renderInsights={false}
          previewMarkdownFences={false}
          parseRawHtml={false}
        />
      </div>
    );
  }
  const content = note.kind === "question" ? note.content.replace(chineseReply, "") : note.content;
  return <p className="text-sm break-words whitespace-pre-wrap">{content}</p>;
}

function ProposalDiff({
  proposal,
  ignored,
  stale,
  running,
  canApply,
  busy,
  onApply,
  onIgnore,
  onRestore,
}: {
  proposal: NonNullable<TaskCopilotNote["proposal"]>;
  ignored: boolean;
  stale: boolean;
  running: boolean;
  canApply: boolean;
  busy: boolean;
  onApply: () => void;
  onIgnore: () => void;
  onRestore: () => void;
}) {
  const fields = {
    title: "标题",
    description: "任务描述",
    acceptance: "验收条件",
    dependencies: "依赖",
  };
  const dismissed = proposal.status === "pending" && ignored;
  const pending = proposal.status === "pending" && !dismissed;
  return (
    <details open={pending} className="min-w-0 rounded-md border border-border bg-muted/25 p-3">
      <summary className="cursor-pointer text-sm font-medium">
        {pending
          ? stale
            ? "提案已过期"
            : "查看拟议改动"
          : dismissed
            ? "已忽略的提案"
            : "已应用的改动"}
      </summary>
      <div className="mt-3 grid min-w-0 gap-3">
        {proposal.changes.map(({ field, before, after }) => (
          <section key={field} className="grid min-w-0 gap-1.5">
            <h5 className="text-xs font-semibold">{fields[field]}</h5>
            <dl className="grid min-w-0 gap-2 sm:grid-cols-2">
              <div className="min-w-0 rounded-md border border-destructive/25 bg-destructive/5 p-2">
                <dt className="text-xs font-semibold">修改前</dt>
                <dd className="mt-1 text-xs break-words whitespace-pre-wrap">{before}</dd>
              </div>
              <div className="min-w-0 rounded-md border border-emerald-500/30 bg-emerald-500/5 p-2">
                <dt className="text-xs font-semibold">修改后</dt>
                <dd className="mt-1 text-xs break-words whitespace-pre-wrap">{after}</dd>
              </div>
            </dl>
          </section>
        ))}
        {pending && !stale && canApply && (
          <div className="grid gap-2">
            {running && (
              <p className="text-xs text-muted-foreground">
                应用后，原有执行结果无法用于交付修改后的任务。
              </p>
            )}
            <div className="flex flex-wrap gap-2">
              <Button size="sm" disabled={busy} onClick={onApply}>
                确认并应用
              </Button>
              <Button size="sm" variant="outline" disabled={busy} onClick={onIgnore}>
                忽略提案
              </Button>
            </div>
          </div>
        )}
        {dismissed && canApply && (
          <div>
            <Button size="sm" variant="outline" disabled={busy} onClick={onRestore}>
              重新查看提案
            </Button>
          </div>
        )}
      </div>
    </details>
  );
}
