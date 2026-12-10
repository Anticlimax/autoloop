import { Dialog } from "@base-ui/react/dialog";
import { useGT } from "gt-react";
import {
  ChevronDown,
  Ellipsis,
  History,
  Plus,
  RotateCcw,
  Settings2,
  Snowflake,
  X,
} from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Button } from "../ui/button";
import { Collapsible, CollapsiblePanel, CollapsibleTrigger } from "../ui/collapsible";
import { Input } from "../ui/input";
import { Menu, MenuItem, MenuPopup, MenuTrigger } from "../ui/menu";
import { useAutoLoop } from "./api";
import { ProjectWorktrees } from "./ProjectWorktrees";
import { autoLoopJson } from "./transport";
import { Dot, Skeleton } from "./ui";

export interface RegisteredProject {
  slug: string;
  name: string;
  repo_path: string;
  default_branch: string;
  max_concurrent: number;
  paused: boolean;
}

export function useRegisteredProjects(revision: number) {
  const { fetch } = useAutoLoop();
  const [projects, setProjects] = useState<RegisteredProject[]>();
  const [failed, setFailed] = useState(false);
  const [retry, setRetry] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    void autoLoopJson<{ projects: RegisteredProject[] }>(
      fetch,
      "/projects",
      undefined,
      controller.signal,
    )
      .then((data) => {
        if (!controller.signal.aborted) {
          setProjects(data.projects);
          setFailed(false);
        }
      })
      .catch(() => {
        if (!controller.signal.aborted) setFailed(true);
      });
    return () => controller.abort();
  }, [fetch, retry, revision]);

  function reload() {
    setFailed(false);
    setRetry((value) => value + 1);
  }

  return { projects, failed, reload };
}

type ProjectSettings = {
  name: string;
  slug: string;
  configuration: RegisteredProject | undefined;
  loading: boolean;
  reload: () => void;
};

export function ProjectManagement({
  canOperate,
  onChange,
  settings,
  direct = false,
}: {
  canOperate: boolean;
  onChange: () => void;
  settings?: ProjectSettings;
  direct?: boolean;
}) {
  const { fetch } = useAutoLoop();
  const gt = useGT();
  const trigger = useRef<HTMLButtonElement>(null);
  const returnFocus = useRef<HTMLButtonElement>(null);
  const [container, setContainer] = useState<HTMLElement | null>(null);
  const [open, setOpen] = useState(false);
  const [view, setView] = useState<"settings" | "cleanup">("settings");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const cleanupTitle = gt`Worktree cleanup`;
  const title = view === "cleanup" ? cleanupTitle : settings ? "项目设置" : "接入项目";
  const configuration = settings?.configuration;
  const path = settings
    ? "/projects/" + encodeURIComponent(settings.slug) + "/update"
    : "/projects";

  function show(opener: HTMLButtonElement | null, nextView: typeof view = "settings") {
    const shell = opener?.closest<HTMLElement>(".autoloop-shell");
    if (!shell) return;
    returnFocus.current = opener;
    setContainer(shell);
    setView(nextView);
    setError("");
    setOpen(true);
  }

  async function submit(body: object) {
    if (!canOperate || busy) return;
    setBusy(true);
    setError("");
    try {
      await autoLoopJson(fetch, path, body);
      setOpen(false);
      onChange();
    } catch (error) {
      setError(error instanceof Error ? error.message : "项目配置未保存。");
    } finally {
      setBusy(false);
    }
  }

  if (!settings && !canOperate) return null;

  return (
    <>
      {settings && direct ? (
        <Button
          variant="outline"
          size="sm"
          aria-haspopup="dialog"
          onClick={(event) => show(event.currentTarget)}
        >
          <Settings2 size={16} aria-hidden="true" /> 项目设置
        </Button>
      ) : settings ? (
        <Menu modal={false}>
          <MenuTrigger
            ref={trigger}
            render={<Button variant="ghost-muted" size="icon" />}
            aria-label={settings.name + "的项目操作"}
          >
            <Ellipsis size={18} aria-hidden="true" />
          </MenuTrigger>
          <MenuPopup align="end" width="content">
            <MenuItem onClick={() => show(trigger.current)}>
              <Settings2 size={16} aria-hidden="true" />
              项目设置
            </MenuItem>
            <MenuItem onClick={() => show(trigger.current, "cleanup")}>{cleanupTitle}</MenuItem>
          </MenuPopup>
        </Menu>
      ) : (
        <button
          ref={trigger}
          className="workbench-primary"
          type="button"
          onClick={() => show(trigger.current)}
        >
          <Plus size={16} aria-hidden="true" />
          接入项目
        </button>
      )}
      <Dialog.Root
        open={open}
        onOpenChange={(next) => {
          if (!busy) setOpen(next);
        }}
      >
        {container && (
          <Dialog.Portal container={container}>
            <Dialog.Backdrop className="project-modal-backdrop" forceRender />
            <Dialog.Popup
              className="project-modal surface"
              data-settings={settings && view === "settings" ? "" : undefined}
              finalFocus={returnFocus}
            >
              <header className="project-modal-header">
                <div>
                  <Dialog.Title>{title}</Dialog.Title>
                  <Dialog.Description>
                    {settings ? settings.name : "将主机上的 Git 仓库接入 AutoLoop。"}
                  </Dialog.Description>
                </div>
                <Dialog.Close
                  className="icon-button"
                  aria-label={
                    view === "cleanup"
                      ? gt({ context: "button, closes the dialog" })`Close`
                      : "关闭" + title
                  }
                  disabled={busy}
                >
                  <X size={16} aria-hidden="true" />
                </Dialog.Close>
              </header>
              {view !== "settings" ? null : settings && !configuration ? (
                <div className="project-modal-body">
                  <p role="status">
                    {settings.loading ? "正在读取项目配置…" : "项目配置暂时无法读取。"}
                  </p>
                  {!settings.loading && <Button onClick={settings.reload}>重新读取</Button>}
                </div>
              ) : (
                <form
                  className="project-modal-body"
                  onSubmit={(event) => {
                    event.preventDefault();
                    const data = new FormData(event.currentTarget);
                    void submit(
                      configuration
                        ? {
                            name: data.get("name"),
                            default_branch: data.get("branch"),
                            max_concurrent: Number(data.get("concurrency")),
                          }
                        : { name: data.get("name"), repo_path: data.get("repo") },
                    );
                  }}
                >
                  <label>
                    项目名称
                    <Input
                      name="name"
                      defaultValue={configuration?.name}
                      maxLength={100}
                      required
                      readOnly={!canOperate}
                    />
                  </label>
                  {configuration ? (
                    <div className="project-modal-fields">
                      <label>
                        默认分支
                        <Input
                          name="branch"
                          defaultValue={configuration.default_branch}
                          required
                          readOnly={!canOperate}
                        />
                      </label>
                      <label>
                        并发任务数
                        <Input
                          name="concurrency"
                          type="number"
                          min={1}
                          max={8}
                          defaultValue={configuration.max_concurrent}
                          required
                          readOnly={!canOperate}
                        />
                      </label>
                    </div>
                  ) : (
                    <label>
                      主机上的 Git 仓库路径
                      <Input name="repo" required placeholder="/Users/me/project/repo" />
                    </label>
                  )}
                  {error && (
                    <p className="project-modal-error" role="alert">
                      {error}
                    </p>
                  )}
                  <footer className="project-modal-actions">
                    {configuration && canOperate && (
                      <button
                        type="button"
                        className="text-button project-schedule"
                        disabled={busy}
                        onClick={() => void submit({ paused: !configuration.paused })}
                      >
                        {configuration.paused ? "恢复调度" : "暂停调度"}
                      </button>
                    )}
                    <Dialog.Close className="outline-button" disabled={busy}>
                      {canOperate ? "取消" : "关闭"}
                    </Dialog.Close>
                    {canOperate && (
                      <button type="submit" className="workbench-primary" disabled={busy}>
                        {busy ? "正在提交…" : configuration ? "保存设置" : "接入项目"}
                      </button>
                    )}
                  </footer>
                </form>
              )}
              {open && settings && view === "cleanup" && (
                <ProjectWorktrees
                  key={settings.slug}
                  slug={settings.slug}
                  canOperate={canOperate}
                  standalone
                />
              )}
              {open && settings && view === "settings" && (
                <ProjectDrills
                  key={settings.slug}
                  slug={settings.slug}
                  canOperate={canOperate}
                  onChange={onChange}
                />
              )}
            </Dialog.Popup>
          </Dialog.Portal>
        )}
      </Dialog.Root>
    </>
  );
}

const drillTypes = [
  {
    id: "onboarding",
    title: "冷启动演习",
    icon: Snowflake,
  },
  {
    id: "recovery",
    title: "恢复演习",
    icon: RotateCcw,
  },
  {
    id: "evolution_replay",
    title: "回放演习",
    icon: History,
  },
] as const;

type DrillKind = (typeof drillTypes)[number]["id"];

interface DrillReport {
  id: string;
  kind: DrillKind;
  passed: boolean;
  created_at?: string;
  status?: string;
  reason?: string;
  checks?: Array<{ status?: string; reason?: string }>;
}

const sampleReasons: Record<string, string> = {
  no_sample: "当前项目没有可用于本次演习的记录。",
  no_replayable_recovery_receipt: "当前项目没有可回放的阻塞或中断任务回执。",
  no_friction_or_proposal: "当前项目没有可回放的进化提案或摩擦信号。",
};

function noSampleReason(status?: string, reason?: string) {
  if (reason && Object.hasOwn(sampleReasons, reason)) return sampleReasons[reason];
  return status === "no_sample" ? sampleReasons.no_sample : undefined;
}

function drillResult(report: DrillReport) {
  if (report.passed) return { label: "已通过", tone: "success" };
  const onlyCheck = report.checks?.length === 1 ? report.checks[0] : undefined;
  const reason =
    noSampleReason(undefined, report.reason) ??
    noSampleReason(onlyCheck?.status, onlyCheck?.reason) ??
    noSampleReason(report.status);
  return reason
    ? { label: "暂无样本", tone: "neutral", reason }
    : { label: "未通过", tone: "danger" };
}

function DrillStatus({ label, tone }: { label: string; tone: string }) {
  return (
    <span className="memory-status">
      <Dot tone={tone} />
      {label}
    </span>
  );
}

export function ProjectDrills({
  slug,
  canOperate,
  onChange,
}: {
  slug: string;
  canOperate: boolean;
  onChange: () => void;
}) {
  const { fetch } = useAutoLoop();
  const path = `/projects/${encodeURIComponent(slug)}`;
  const [loaded, setLoaded] = useState(false);
  const [history, setHistory] = useState<DrillReport[] | null>();
  const [historyError, setHistoryError] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [pending, setPending] = useState<DrillKind>();
  const [failed, setFailed] = useState<DrillKind>();
  const [receipts, setReceipts] = useState<DrillReport[]>([]);

  useEffect(() => {
    if (!loaded) return;
    const controller = new AbortController();
    void autoLoopJson<{ drill_reports?: DrillReport[] }>(
      fetch,
      `${path}/memory`,
      undefined,
      controller.signal,
    )
      .then((snapshot) => {
        if (controller.signal.aborted) return;
        const reports = snapshot.drill_reports ?? [];
        setHistory(snapshot.drill_reports ?? null);
        setReceipts((current) =>
          current.filter(({ id }) => !reports.some((report) => report.id === id)),
        );
        setHistoryError(false);
      })
      .catch(() => {
        if (!controller.signal.aborted) setHistoryError(true);
      });
    return () => controller.abort();
  }, [fetch, loaded, path, refresh]);

  async function run(kind: DrillKind) {
    if (!canOperate || pending) return;
    setPending(kind);
    setFailed(undefined);
    try {
      const receipt = await autoLoopJson<DrillReport>(fetch, `${path}/drill`, { kind });
      if (!receipt.id || receipt.kind !== kind || typeof receipt.passed !== "boolean") {
        throw new Error("未收到有效的演习回执");
      }
      setReceipts((current) => [receipt, ...current].slice(0, 20));
    } catch {
      setFailed(kind);
    } finally {
      setPending(undefined);
      setRefresh((value) => value + 1);
      onChange();
    }
  }

  const reports = [...receipts, ...(history ?? [])].slice(0, 20);

  return (
    <Collapsible
      data-project-self-check=""
      onOpenChange={(expanded) => {
        if (expanded) setLoaded(true);
      }}
    >
      <CollapsibleTrigger data-project-self-check-trigger="">
        环境自检（沙盒演习）
        <ChevronDown size={16} aria-hidden="true" />
      </CollapsibleTrigger>
      <CollapsiblePanel animate={false} keepMounted>
        <div className="project-self-check-content">
          <div className="memory-drills">
            {drillTypes.map(({ id, title, icon: Icon }) => {
              const latest = reports.find((report) => report.kind === id);
              const result = latest && drillResult(latest);
              const status =
                pending === id
                  ? { label: "演习中", tone: "info" }
                  : failed === id
                    ? { label: "未确认", tone: "danger" }
                    : (result ?? { label: canOperate ? "可运行" : "只读", tone: "neutral" });
              return (
                <article className="surface memory-drill" key={id}>
                  <div className="memory-card-header">
                    <span className="memory-drill-icon">
                      <Icon size={18} aria-hidden="true" />
                    </span>
                    <DrillStatus {...status} />
                  </div>
                  <h3>{title}</h3>
                  {pending !== id && failed !== id && result?.reason && <p>{result.reason}</p>}
                  {failed === id && <p role="alert">未收到演习结果，请查看历史报告或重试。</p>}
                  {canOperate && (
                    <div className="memory-drill-action">
                      <button
                        className="workbench-primary"
                        type="button"
                        disabled={pending !== undefined}
                        onClick={() => void run(id)}
                      >
                        {pending === id ? "正在运行…" : `运行${title}`}
                      </button>
                    </div>
                  )}
                </article>
              );
            })}
          </div>
          <section className="surface memory-history" aria-label="历史演习报告" aria-live="polite">
            <h3>历史演习报告</h3>
            {historyError ? (
              <div className="flex flex-wrap items-center gap-2">
                <p>暂时无法读取演习历史。</p>
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => setRefresh((value) => value + 1)}
                >
                  重试
                </Button>
              </div>
            ) : history === undefined ? (
              <Skeleton count={1} />
            ) : (
              reports.length === 0 && (
                <p>{history ? "暂无演习报告。" : "项目接口未返回演习历史。"}</p>
              )
            )}
            {reports.length > 0 && (
              <ul>
                {reports.map((report) => {
                  const result = drillResult(report);
                  return (
                    <li key={report.id}>
                      <div>
                        <strong>
                          {drillTypes.find(({ id }) => id === report.kind)?.title ?? "沙盒演习"}
                        </strong>
                        {report.created_at && (
                          <time dateTime={report.created_at}>
                            {new Date(report.created_at).toLocaleString("zh-CN")}
                          </time>
                        )}
                        {result.reason && <p>{result.reason}</p>}
                      </div>
                      <DrillStatus {...result} />
                    </li>
                  );
                })}
              </ul>
            )}
          </section>
        </div>
      </CollapsiblePanel>
    </Collapsible>
  );
}
