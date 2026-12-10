import { useRef, useState, type ReactNode } from "react";
import { CalendarDays, ChevronRight, Flag, Folder, Pencil, RefreshCw } from "lucide-react";
import { Button } from "../ui/button";
import { Calendar } from "../ui/calendar";
import {
  Dialog,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogPopup,
  DialogTitle,
  DialogTrigger,
} from "../ui/dialog";
import { Popover, PopoverClose, PopoverPopup, PopoverTrigger } from "../ui/popover";
import { Select, SelectItem, SelectPopup, SelectTrigger } from "../ui/select";
import ChatMarkdown from "../ChatMarkdown";
import { RequestError, useAutoLoop } from "./api";
import { TaskPriority, TaskStatus, workflowStateLabels } from "./TaskBadges";
import { plainTaskText, plainTaskTitle, type ColumnKey, type TaskDetail } from "./model";

const requirementLabels = {
  work_goal: "交付目标",
  original_request: "原始需求",
  environment: "验收环境",
  entry: "操作入口",
  example: "代表输入",
  result: "预期结果",
  preserve: "保留行为",
  tolerance: "验收容忍",
  acceptance: "验收条件",
  clarification: "补充说明",
};

const priorities = [
  { value: 1, label: "紧急" },
  { value: 2, label: "高" },
  { value: 3, label: "普通" },
  { value: 4, label: "低" },
];

interface Draft {
  field: "title" | "description";
  original: string;
  text: string;
}

const archivableStates = new Set([
  "Inbox",
  "Backlog",
  "Todo",
  "Ready",
  "InReview",
  "Blocked",
  "WaitingHuman",
]);
const activeArchiveStatuses = new Set([
  "preparing",
  "starting",
  "running",
  "waiting",
  "stopping",
  "checking",
  "intent_written",
  "spawned",
  "frozen_unreconciled",
]);

export function TaskArchiveButton({
  detail,
  onArchived,
  onRefresh,
}: {
  detail: TaskDetail;
  onArchived: () => void;
  onRefresh: () => void;
}) {
  const { fetch } = useAutoLoop();
  const [open, setOpen] = useState(false);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  if (
    !archivableStates.has(detail.state ?? "") ||
    [detail.execution?.status, detail.execution?.run_status].some(
      (status) => status && activeArchiveStatuses.has(status),
    )
  )
    return null;

  async function archive() {
    if (pending) return;
    setPending(true);
    setError("");
    try {
      const project = encodeURIComponent(detail.project.slug);
      const task = encodeURIComponent(detail.task.task_key);
      const response = await fetch(`/projects/${project}/tasks/${task}/archive`, {
        body: JSON.stringify({ reason: "用户在工作台确认归档", version: detail.version }),
      });
      if (response.status === 409) {
        onRefresh();
        setError("任务状态已变化，正在载入最新详情。");
        return;
      }
      if (response.status === 404) {
        setError("当前工作台无法访问任务归档接口。");
        return;
      }
      if (!response.ok || (await response.json()).state !== "Cancelled") {
        throw new Error("未收到归档回执");
      }
      setOpen(false);
      onArchived();
    } catch {
      setError("归档未得到确认，请重试。");
    } finally {
      setPending(false);
    }
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!pending) {
          setOpen(next);
          setError("");
        }
      }}
    >
      <DialogTrigger render={<Button size="sm" variant="ghost" />}>归档</DialogTrigger>
      <DialogPopup showCloseButton={false}>
        <DialogHeader>
          <DialogTitle>确认归档任务？</DialogTitle>
          <DialogDescription>
            归档会取消该任务并将它移出活跃看板。任务记录会保留。
          </DialogDescription>
          {error && (
            <p role="alert" className="text-sm text-destructive">
              {error}
            </p>
          )}
        </DialogHeader>
        <DialogFooter>
          <Button size="sm" variant="outline" disabled={pending} onClick={() => setOpen(false)}>
            返回
          </Button>
          <Button size="sm" variant="destructive" disabled={pending} onClick={() => void archive()}>
            {pending ? "正在归档…" : "确认归档"}
          </Button>
        </DialogFooter>
      </DialogPopup>
    </Dialog>
  );
}

export function TaskEditor({
  detail,
  title,
  column,
  project,
  updated,
  sourceState,
  slug,
  children,
  canOperate,
  saved,
  refresh,
}: {
  detail: TaskDetail;
  title: string;
  column?: ColumnKey | undefined;
  project: string;
  updated: string;
  sourceState?: string | undefined;
  slug: string;
  children: ReactNode;
  canOperate: boolean;
  saved: (next: TaskDetail | undefined, version: number) => void;
  refresh: () => void;
}) {
  const { api } = useAutoLoop();
  const [draft, setDraft] = useState<Draft>();
  const [working, setWorking] = useState<"save" | "translate">();
  const saving = working !== undefined;
  const inFlight = useRef(false);
  const technical = useRef<HTMLDetailsElement>(null);
  const [message, setMessage] = useState<{ text: string; error?: boolean }>();
  const writable = canOperate && detail.version !== undefined;
  const editContent = writable && detail.can_edit_content;
  const spec = detail.technical_spec;
  const description = detail.description ?? spec?.description ?? "";
  const brief = detail.human_brief;
  const plainTitle = plainTaskTitle(title);
  const status = brief?.current_status_plain || plainTaskText(detail.task.status_label) || "待确认";
  const canTranslate = canOperate && !detail.description_withheld;
  const editableStates = detail.editable_states ?? [];
  const requirement = Object.entries(requirementLabels).flatMap(([key, label]) => {
    const value = detail.requirement?.[key];
    return value ? [{ key, label, value }] : [];
  });

  async function runChange(mode: "save" | "translate", change: () => Promise<string>) {
    if (inFlight.current) return false;
    inFlight.current = true;
    setWorking(mode);
    setMessage(undefined);
    try {
      setMessage({ text: await change() });
      return true;
    } catch (error) {
      const statusCode = error instanceof RequestError ? error.status : undefined;
      if (statusCode === 409) refresh();
      const text =
        statusCode === 409
          ? "任务刚被更新，正在载入最新版本。"
          : mode === "save"
            ? "保存失败，请检查内容后重试。"
            : statusCode === 404 || statusCode === 405
              ? "当前工作台暂未接通翻译服务。你可以在技术规格中查看原文。"
              : "暂时无法生成人话概览，请重试。";
      setMessage({ error: true, text });
      return false;
    } finally {
      inFlight.current = false;
      setWorking(undefined);
    }
  }

  async function save(changes: Parameters<typeof api.updateTask>[2]) {
    const currentVersion = detail.version;
    if (!writable || currentVersion === undefined) return false;
    return runChange("save", async () => {
      const { version } = await api.updateTask(detail.task.task_key, currentVersion, changes);
      const next = await api
        .task(slug, detail.task.task_key, AbortSignal.timeout(6000))
        .catch(() => undefined);
      saved(next, version);
      return "已保存";
    });
  }

  function translate() {
    if (!canTranslate) return;
    void runChange("translate", async () => {
      const { version, human_brief } = await api.translateTaskBrief(
        detail.task.task_key,
        detail.version,
      );
      if (!human_brief?.summary) {
        if (version !== detail.version) refresh();
        throw new RequestError(0);
      }
      saved({ ...detail, human_brief, version }, version);
      return "已更新人话概览";
    });
  }

  function startEdit(field: Draft["field"], value: string) {
    setMessage(undefined);
    setDraft({ field, original: value, text: value });
  }

  async function saveDraft() {
    if (!draft) return;
    const current = draft.field === "title" ? title : description;
    if (current !== draft.original) {
      setMessage({
        text: "此字段已有新内容，请复制需要保留的草稿，再取消并重新编辑。",
        error: true,
      });
      return;
    }
    const value = draft.field === "title" ? draft.text.trim() : draft.text;
    if ((draft.field === "title" && !value) || value === current) return;
    if (await save({ [draft.field]: value })) setDraft(undefined);
  }

  const controls = draft && (
    <div className="task-inline-actions">
      <button
        type="button"
        className="outline-button"
        disabled={saving}
        onClick={() => {
          setDraft(undefined);
          setMessage(undefined);
        }}
      >
        取消
      </button>
      <button
        type="submit"
        className="primary-button task-save-inline"
        disabled={
          saving ||
          !editContent ||
          draft.text === draft.original ||
          (draft.field === "title" && !draft.text.trim())
        }
      >
        保存
      </button>
    </div>
  );

  return (
    <div className="task-editor">
      <div className="task-drawer-heading">
        {draft?.field === "title" ? (
          <form
            className="task-inline-form"
            onSubmit={(event) => {
              event.preventDefault();
              void saveDraft();
            }}
          >
            <h2 id="drawer-title" className="sr-only">
              {plainTitle || "任务详情"}
            </h2>
            <input
              autoFocus
              className="task-title-input"
              aria-label="任务标题"
              required
              maxLength={600}
              disabled={saving}
              value={draft.text}
              onChange={(event) => setDraft({ ...draft, text: event.target.value })}
            />
            {controls}
          </form>
        ) : (
          <div className="task-label-row">
            <h2 id="drawer-title">{plainTitle || "任务详情"}</h2>
            {editContent && (
              <button
                className="icon-button task-pencil"
                type="button"
                aria-label="编辑标题"
                disabled={saving || !!draft}
                onClick={() => startEdit("title", title)}
              >
                <Pencil size={14} />
              </button>
            )}
          </div>
        )}
      </div>
      <dl className="task-fields">
        <div>
          <dt>状态</dt>
          <dd>
            {writable && editableStates.length > 1 ? (
              <TaskProperty
                label="状态"
                value={detail.state ?? editableStates[0] ?? ""}
                disabled={saving}
                onChange={(state) => void save({ state })}
                options={editableStates.map((state) => ({
                  value: state,
                  label: workflowStateLabels[state] ?? state,
                }))}
              >
                <TaskStatus label={status} column={column} />
              </TaskProperty>
            ) : (
              <TaskStatus label={status} column={column} />
            )}
          </dd>
        </div>
        <div>
          <dt>优先级</dt>
          <dd>
            {writable ? (
              <TaskProperty
                label="优先级"
                value={String(detail.priority_value ?? 3)}
                disabled={saving}
                onChange={(priority) => void save({ priority: Number(priority) })}
                options={priorities.map(({ value, label }) => ({ value: String(value), label }))}
              >
                <Flag aria-hidden="true" />
                {detail.task.priority || "普通"}
              </TaskProperty>
            ) : (
              <TaskPriority label={detail.task.priority} />
            )}
          </dd>
        </div>
        <div>
          <dt>项目</dt>
          <dd className="task-field-value">
            <Folder size={14} aria-hidden="true" />
            {project}
          </dd>
        </div>
        <div>
          <dt>截止日期</dt>
          <dd>
            {writable ? (
              <TaskDate
                value={detail.due_date}
                disabled={saving}
                onChange={(due_date) => void save({ due_date })}
              />
            ) : (
              <span className="task-field-value">
                <CalendarDays size={14} aria-hidden="true" />
                {detail.due_date || "未设置"}
              </span>
            )}
          </dd>
        </div>
        {updated && (
          <div>
            <dt>最近更新</dt>
            <dd>{updated}</dd>
          </div>
        )}
      </dl>
      {(message || saving) && (
        <p
          className={message?.error ? "task-save-error" : "task-save-status"}
          role={message?.error ? "alert" : "status"}
        >
          {message?.text || (working === "translate" ? "正在生成人话概览…" : "保存中…")}
        </p>
      )}
      <div className="task-overview" aria-label="任务概览" role="group">
        {(brief?.summary || canTranslate) && (
          <section>
            <div className="flex items-center justify-between gap-2">
              <h3>要做什么</h3>
              {canTranslate && (
                <Button size="sm" variant="ghost" disabled={saving || !!draft} onClick={translate}>
                  <RefreshCw aria-hidden="true" />
                  {brief?.summary ? "刷新概览" : "生成概览"}
                </Button>
              )}
            </div>
            {brief?.summary && <p>{brief.summary}</p>}
          </section>
        )}
        {brief?.user_outcome && (
          <section>
            <h3>做完有什么变化</h3>
            <p>{brief.user_outcome}</p>
          </section>
        )}
        {brief?.scope_plain && (
          <section>
            <h3>影响范围</h3>
            <p>{brief.scope_plain}</p>
          </section>
        )}
        <section>
          <h3>当前进展</h3>
          <p>
            <strong>{status}</strong>
            {brief?.human_attention && <> · {brief.human_attention}</>}
          </p>
          {!!detail.pending_decisions.length && (
            <button
              className="text-button"
              type="button"
              onClick={() => {
                if (!technical.current) return;
                technical.current.open = true;
                technical.current.querySelector<HTMLElement>("#task-pending-decisions")?.focus();
              }}
            >
              查看待确认事项
            </button>
          )}
        </section>
      </div>
      <details ref={technical} className="task-technical">
        <summary>
          <ChevronRight size={16} aria-hidden="true" /> 查看技术规格
        </summary>
        <div className="task-technical-body">
          {(plainTitle !== title || sourceState) && (
            <dl className="requirement-fields">
              {plainTitle !== title && (
                <div>
                  <dt>原始标题</dt>
                  <dd>{title}</dd>
                </div>
              )}
              {sourceState && (
                <div>
                  <dt>迁入时状态</dt>
                  <dd>{sourceState}</dd>
                </div>
              )}
            </dl>
          )}
          {(description || editContent || detail.description_withheld) && (
            <section>
              <div className="task-section-heading">
                <h3>任务说明</h3>
                {editContent && !detail.description_withheld && draft?.field !== "description" && (
                  <button
                    className="text-button task-body-edit"
                    type="button"
                    disabled={saving || !!draft}
                    onClick={() => startEdit("description", description)}
                  >
                    <Pencil size={13} /> 编辑正文
                  </button>
                )}
              </div>
              {draft?.field === "description" ? (
                <form
                  className="task-inline-form"
                  onSubmit={(event) => {
                    event.preventDefault();
                    void saveDraft();
                  }}
                >
                  <textarea
                    autoFocus
                    className="task-description-input"
                    aria-label="任务说明，支持 Markdown"
                    rows={8}
                    maxLength={12000}
                    disabled={saving}
                    value={draft.text}
                    onChange={(event) => setDraft({ ...draft, text: event.target.value })}
                  />
                  {controls}
                </form>
              ) : description ? (
                <div className="task-markdown">
                  <ChatMarkdown
                    cwd={undefined}
                    text={description}
                    renderInsights={false}
                    previewMarkdownFences={false}
                    parseRawHtml={false}
                  />
                </div>
              ) : (
                <p className="task-description-empty">
                  {detail.description_withheld ? "正文含敏感信息，已隐藏。" : "暂无任务说明"}
                </p>
              )}
            </section>
          )}
          {!!requirement.length && (
            <section>
              <h3>需求字段</h3>
              <dl className="requirement-fields">
                {requirement.map(({ key, label, value }) => (
                  <div key={key}>
                    <dt>{label}</dt>
                    <dd>{value}</dd>
                  </div>
                ))}
              </dl>
            </section>
          )}
          {spec?.planned_description && spec.planned_description !== description && (
            <section>
              <h3>执行说明</h3>
              <div className="task-markdown">
                <ChatMarkdown
                  cwd={undefined}
                  text={spec.planned_description}
                  renderInsights={false}
                  previewMarkdownFences={false}
                  parseRawHtml={false}
                />
              </div>
            </section>
          )}
          {(
            [
              ["代码范围", spec?.write_scope],
              ["前置条件", spec?.prerequisites],
              ["验收条件", spec?.acceptance],
            ] as const
          ).map(([label, value]) =>
            value == null ? null : (
              <section key={label}>
                <h3>{label}</h3>
                <pre>{typeof value === "string" ? value : JSON.stringify(value, null, 2)}</pre>
              </section>
            ),
          )}
          {children}
        </div>
      </details>
    </div>
  );
}

function TaskProperty({
  label,
  value,
  options,
  onChange,
  disabled,
  children,
}: {
  label: string;
  value: string;
  options: { value: string; label: string }[];
  onChange: (value: string) => void;
  disabled: boolean;
  children: ReactNode;
}) {
  return (
    <Select
      items={options}
      value={value}
      disabled={disabled}
      onValueChange={(next) => {
        if (next !== null) onChange(next);
      }}
    >
      <SelectTrigger variant="ghost" size="compact" aria-label={label}>
        {children}
      </SelectTrigger>
      <SelectPopup alignItemWithTrigger={false}>
        {options.map((option) => (
          <SelectItem key={option.value} value={option.value}>
            {option.label}
          </SelectItem>
        ))}
      </SelectPopup>
    </Select>
  );
}

const calendarDate = new Intl.DateTimeFormat("sv-SE", { calendar: "gregory" });

function TaskDate({
  value,
  disabled,
  onChange,
}: {
  value: string | undefined;
  disabled: boolean;
  onChange: (value: string | null) => void;
}) {
  const [open, setOpen] = useState(false);
  const date = value ? new Date(value + "T12:00:00") : undefined;
  const selected = date && Number.isFinite(date.getTime()) ? date : undefined;
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger
        render={<Button size="sm" variant="ghost" disabled={disabled} />}
        aria-label={"截止日期：" + (value || "未设置")}
      >
        <CalendarDays aria-hidden="true" />
        {value || "未设置"}
      </PopoverTrigger>
      <PopoverPopup align="start" padding="compact">
        <Calendar
          mode="single"
          required
          selected={selected}
          {...(selected === undefined ? {} : { defaultMonth: selected })}
          autoFocus
          onSelect={(day) => {
            setOpen(false);
            const next = calendarDate.format(day);
            if (next !== value) onChange(next);
          }}
        />
        {value && (
          <div className="mt-1 flex justify-end border-t pt-1">
            <PopoverClose
              render={<Button size="sm" variant="ghost" />}
              onClick={() => onChange(null)}
            >
              清除截止日期
            </PopoverClose>
          </div>
        )}
      </PopoverPopup>
    </Popover>
  );
}
