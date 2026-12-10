import { LiveControls } from "./steering/LiveControls";
import { useEffect, useRef, useState } from "react";
import { ChevronDown, ChevronLeft, Diamond } from "lucide-react";
import { ActivityPage, ReminderLink } from "./Activity";
import { RequestError, useAutoLoop, type WorkspacePickupStatus } from "./api";
import { useTheme } from "../../hooks/useTheme";
import { MemoryDrillView } from "./MemoryDrillView";
import { ProjectManagement } from "./ProjectManagement";
import "./tokens.css";
import "./styles.css";
import "./pages.css";
import { approvalMessage, useDecisions } from "./decisions";
import { Inbox, InboxFilters, InboxLoading } from "./Inbox";
import { boardHref, ProjectBoard, ProjectMetrics, Projects, projectRunStatus } from "./Projects";
import { useReminders } from "./reminders";
import {
  businessText,
  count,
  health,
  waiting,
  type Decision,
  type Overview,
  type Project,
} from "./model";
import { Dot, Empty, Skeleton } from "./ui";

const entries = [
  { id: "inbox", name: "待我拍板", href: "#/" },
  { id: "projects", name: "项目", href: "#/projects" },
  { id: "activity", name: "执行动态", href: "#/activity" },
  { id: "memory", name: "记忆与技能", href: "#/memory" },
] as const;

function route() {
  const [, page, slug, task, key, extra] = location.hash.replace(/^#/, "").split("/");
  if (page === "memory") return { page: "memory", slug: "" };
  if (page === "activity") return { page: "activity", slug: "" };
  if (page === "projects") {
    try {
      return {
        page: "projects",
        slug: slug ? decodeURIComponent(slug) : "",
        task: task && task !== "draft" && task !== "proposal" ? decodeURIComponent(task) : "",
        draft: task === "draft" && /^[a-f0-9]{32}$/.test(key ?? "") ? key : "",
        proposal:
          task === "proposal" && extra === undefined && /^[\w-]{1,100}$/.test(key ?? "") ? key : "",
      };
    } catch {
      return { page: "projects", slug: "" };
    }
  }
  return { page: "inbox", slug: "" };
}

interface Snapshot {
  overview: Overview;
  inbox: Decision[];
}
interface ToastMessage {
  text: string;
  href?: string;
  approval?: { attempt: symbol; message: string } | undefined;
}

function PickupStatus({ status }: { status: WorkspacePickupStatus | null }) {
  if (!status) return <p role="status">暂时无法读取接单状态</p>;
  const { lastSuccessAt, lastFailureReason } = status;
  if (!lastSuccessAt && !lastFailureReason) return null;
  return (
    <p className="workspace-pickup-status" role="status">
      {lastSuccessAt && (
        <span>
          最近成功接单{" "}
          <time dateTime={lastSuccessAt}>{new Date(lastSuccessAt).toLocaleString()}</time>
        </span>
      )}
      {lastFailureReason && <span>最近接单失败原因 {lastFailureReason}</span>}
    </p>
  );
}

function ProjectSwitch({ projects, activeSlug }: { projects: Project[]; activeSlug: string }) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const root = useRef<HTMLDivElement>(null);
  const active = projects.find((project) => project.slug === activeSlug);
  useEffect(() => {
    if (!open) return;
    function onPointer(event: PointerEvent) {
      if (!root.current?.contains(event.target as Node)) setOpen(false);
    }
    function onKey(event: KeyboardEvent) {
      if (event.key === "Escape") setOpen(false);
    }
    document.addEventListener("pointerdown", onPointer);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("pointerdown", onPointer);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);
  const needle = query.trim().toLowerCase();
  const visible = projects.filter((project) =>
    businessText(project.name, "项目").toLowerCase().includes(needle),
  );
  return (
    <div className="project-switch" ref={root}>
      <button
        type="button"
        className="project-switch-trigger"
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label="切换项目"
        onClick={() => {
          setOpen((value) => !value);
          setQuery("");
        }}
      >
        <span className="truncate">{active ? businessText(active.name, "项目") : "切换项目"}</span>
        <ChevronDown size={14} strokeWidth={1.5} aria-hidden="true" />
      </button>
      {open && (
        <div className="project-menu" role="menu" aria-label="切换项目">
          <input
            aria-label="搜索项目"
            placeholder="搜索项目"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            autoFocus
          />
          {visible.length === 0 && <p className="project-menu-empty">没有匹配的项目</p>}
          {visible.map((project) => (
            <a
              key={project.slug}
              role="menuitem"
              href={boardHref(project.slug)}
              aria-current={project.slug === activeSlug ? "true" : undefined}
              onClick={() => setOpen(false)}
            >
              <Dot tone={health[project.health].tone} />
              <span className="truncate">{businessText(project.name, "项目")}</span>
            </a>
          ))}
          <a
            className="project-menu-all"
            role="menuitem"
            href="#/projects"
            onClick={() => setOpen(false)}
          >
            全部项目
          </a>
        </div>
      )}
    </div>
  );
}

export function AutoLoopWorkspace({
  hostSelector,
  canOperate,
  httpBase,
  connectionIssue,
}: {
  hostSelector: React.ReactNode;
  canOperate: boolean;
  httpBase: string | null;
  connectionIssue: string | undefined;
}) {
  const { api } = useAutoLoop();
  const { resolvedTheme } = useTheme();
  const demo = false;
  const handled = new Set<string>();
  const deferred = new Set<string>();
  const events: [] = [];
  const [locationState, setLocation] = useState(route);
  const [snapshot, setSnapshot] = useState<Snapshot>();
  const [pickupStatus, setPickupStatus] = useState<WorkspacePickupStatus | null>();
  const [requestIssue, setRequestIssue] = useState<string>();
  const problem = httpBase ? requestIssue : connectionIssue;
  const [revision, setRevision] = useState(0);
  const [filter, setFilter] = useState("");
  const [sort, setSort] = useState("oldest");
  const [attention, setAttention] = useState(false);
  const [toast, setToast] = useState<ToastMessage>();
  const toastTimer = useRef(0);
  const snapshotRequest = useRef<AbortController>(undefined);
  const page = entries.find((entry) => entry.id === locationState.page) ?? entries[0];

  useEffect(() => {
    const update = () => {
      setLocation(route());
      window.scrollTo(0, 0);
    };
    window.addEventListener("hashchange", update);
    return () => window.removeEventListener("hashchange", update);
  }, []);
  useEffect(() => () => window.clearTimeout(toastTimer.current), []);

  function showToast(message: ToastMessage) {
    setToast(message);
    scheduleToast();
  }
  function scheduleToast() {
    window.clearTimeout(toastTimer.current);
    toastTimer.current = window.setTimeout(() => setToast(undefined), 3000);
  }
  function refreshSnapshot() {
    snapshotRequest.current?.abort();
    snapshotRequest.current = undefined;
    setRevision((previous) => previous + 1);
  }
  const reminders = useReminders(
    demo,
    (message) => showToast({ text: message }),
    Boolean(httpBase),
  );
  const actions = useDecisions(
    demo,
    (item) => {
      setSnapshot(
        (previous) =>
          previous && {
            ...previous,
            inbox: previous.inbox.filter((entry) => entry.gate_id !== item.gate_id),
          },
      );
      refreshSnapshot();
    },
    (item, receipt) => {
      const { label, approval } = receipt;
      const choice = businessText(label, "已选方案");
      showToast({
        text: "已提交：" + choice + " · " + businessText(item.project_name, "项目"),
        href: boardHref(item.project_slug),
        approval: approval && { attempt: approval.attempt, message: approvalMessage(receipt) },
      });
    },
    (receipt) => {
      const approval = receipt.approval;
      if (!approval) return;
      setToast((current) =>
        current?.approval?.attempt === approval.attempt
          ? {
              ...current,
              approval: { attempt: approval.attempt, message: approvalMessage(receipt) },
            }
          : current,
      );
      if (approval.status === "started") refreshSnapshot();
    },
  );
  const { isSettling } = actions;
  useEffect(() => {
    if (!httpBase) return;
    async function refresh() {
      if (snapshotRequest.current || isSettling()) return;
      const ctrl = new AbortController();
      snapshotRequest.current = ctrl;
      const refreshPickup = api.workspacePickupStatus(ctrl.signal).then(
        (status) => {
          if (!ctrl.signal.aborted) setPickupStatus(status);
        },
        () => {
          if (!ctrl.signal.aborted) setPickupStatus(null);
        },
      );
      try {
        const [overview, inbox] = await Promise.all([
          api.overview(ctrl.signal),
          api.inbox(ctrl.signal),
        ]);
        if (!ctrl.signal.aborted && !isSettling()) {
          setSnapshot({ overview, inbox });
          setRequestIssue(undefined);
        }
      } catch (error) {
        if (!ctrl.signal.aborted && !isSettling()) {
          setRequestIssue(
            error instanceof RequestError
              ? error.status
                ? `工作台请求返回 HTTP ${error.status}。`
                : "工作台返回的数据格式有误。"
              : "无法完成工作台请求，请检查主机连接。",
          );
        }
      } finally {
        await refreshPickup;
        if (snapshotRequest.current === ctrl) snapshotRequest.current = undefined;
        ctrl.abort();
      }
    }
    function refreshVisible() {
      if (document.visibilityState === "visible") void refresh();
    }
    void refresh();
    const timer = window.setInterval(refreshVisible, 15000);
    window.addEventListener("focus", refreshVisible);
    document.addEventListener("visibilitychange", refreshVisible);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener("focus", refreshVisible);
      document.removeEventListener("visibilitychange", refreshVisible);
      snapshotRequest.current?.abort();
      snapshotRequest.current = undefined;
    };
  }, [api, revision, isSettling, httpBase]);

  const overview = snapshot?.overview;
  const items = snapshot?.inbox ?? [];
  const projects = overview?.projects ?? [];
  const filterProjects = new Map(projects.map((project) => [project.slug, project.name]));
  for (const item of items) filterProjects.set(item.project_slug, item.project_name);

  const latest = items.reduce((oldest, item) => Math.max(oldest, item.waiting_minutes ?? -1), -1);
  const loading = !overview && !problem;
  const available = Boolean(overview);
  const activeProject = projects.find((project) => project.slug === locationState.slug);
  const attentionButton = (
    <button
      type="button"
      className="pill attention-filter"
      aria-pressed={attention}
      onClick={() => setAttention(!attention)}
    >
      仅看需关注
    </button>
  );
  const activeStatus = activeProject && projectRunStatus(activeProject);
  const pendingDecisions = available && items.length > 0;

  return (
    <div className="autoloop-shell" data-theme={resolvedTheme}>
      <div className="shell">
        <header className="workspace-bar">
          <a className="brand" href="#/">
            <Diamond size={16} strokeWidth={1.75} />
            <span>AutoLoop</span>
          </a>
          <nav className="workspace-tabs" aria-label="主要导航">
            {entries.map(({ id, name, href }) => (
              <a
                key={id}
                href={href}
                aria-current={page.id === id ? "page" : undefined}
                aria-label={
                  id === "inbox" && pendingDecisions
                    ? `${name}，${count(items.length)} 件待处理`
                    : name
                }
              >
                <span>{name}</span>
                {id === "inbox" && pendingDecisions && (
                  <span className="nav-dot" aria-hidden="true" />
                )}
              </a>
            ))}
          </nav>
          <div className="workspace-actions">
            <ProjectSwitch projects={projects} activeSlug={locationState.slug} />
            <ReminderLink reminders={reminders} mobile pending={pendingDecisions} />
          </div>
        </header>
        <div className="workspace">
          <header className={`page-header ${locationState.slug ? "board-header" : ""}`}>
            <Diamond className="mobile-logo" size={20} strokeWidth={1.5} />
            <div className="heading">
              <div className="heading-row">
                {locationState.slug && (
                  <a
                    className="back-mobile icon-button"
                    aria-label="返回项目总览"
                    href="#/projects"
                  >
                    <ChevronLeft size={20} />
                  </a>
                )}
                {locationState.slug && (
                  <a className="breadcrumb" href="#/projects">
                    项目总览 <span>/</span>
                  </a>
                )}
                <h1>
                  {activeProject
                    ? businessText(activeProject.name, "项目看板")
                    : page.id === "projects"
                      ? "项目总览"
                      : page.name}
                </h1>
                {page.id === "inbox" && available && !!items.length && (
                  <span className="page-count">{count(items.length)} 件</span>
                )}
              </div>
              {page.id === "inbox" && available && latest >= 1 && (
                <p>最久一件已等 {waiting(latest)}</p>
              )}
              {page.id === "projects" && available && !locationState.slug && (
                <p>
                  {count(projects.length)} 个项目 ·{" "}
                  {count(projects.filter((project) => project.running > 0).length)} 个在跑
                </p>
              )}
              {activeStatus && (
                <p className="board-health">
                  <Dot tone={activeStatus.tone} />
                  {activeStatus.label}
                </p>
              )}
            </div>

            <div className="header-controls">
              {page.id === "inbox" && available && (
                <InboxFilters
                  projects={filterProjects}
                  filter={filter}
                  sort={sort}
                  onFilter={setFilter}
                  onSort={setSort}
                />
              )}
              {hostSelector}
              {page.id === "projects" && !locationState.slug && available && attentionButton}
              {locationState.slug && (
                <a className="text-button back-desktop" href="#/projects">
                  返回项目总览
                </a>
              )}
            </div>
            {page.id === "projects" && !locationState.slug && available && (
              <ProjectManagement canOperate={canOperate} onChange={refreshSnapshot} />
            )}
          </header>
          <main className={`content ${locationState.slug ? "board-content" : ""}`}>
            {httpBase && pickupStatus !== undefined && <PickupStatus status={pickupStatus} />}
            {page.id === "inbox" && available && (
              <div className="mobile-filters">
                <InboxFilters
                  projects={filterProjects}
                  filter={filter}
                  sort={sort}
                  onFilter={setFilter}
                  onSort={setSort}
                />
              </div>
            )}
            {page.id === "inbox" && loading && <InboxLoading demo={demo} />}
            {page.id === "projects" && loading && <Skeleton />}
            {!loading && !available && (
              <Empty heading="工作台暂时无法连接">
                <p>{problem}</p>
                <div className="empty-actions">
                  <button className="outline-button" onClick={() => setRevision(revision + 1)}>
                    重新连接
                  </button>
                </div>
              </Empty>
            )}
            {page.id !== "activity" && available && problem && (
              <p className="refresh-status" role="status">
                暂时无法刷新工作台，当前显示上次载入的内容。
                <button className="text-button" onClick={() => setRevision(revision + 1)}>
                  重新连接
                </button>
              </p>
            )}
            {page.id === "inbox" && available && overview && (
              <ProjectMetrics overview={overview} oldest={latest} />
            )}
            {page.id === "inbox" && available && (
              <Inbox
                items={items}
                projects={projects}
                filter={filter}
                sort={sort}
                actions={actions}
                demo={demo}
                clearFilter={() => setFilter("")}
              />
            )}
            {page.id === "projects" &&
              available &&
              overview &&
              (locationState.slug ? (
                <ProjectBoard
                  key={locationState.slug}
                  slug={locationState.slug}
                  demo={demo}
                  handled={handled}
                  deferred={deferred}
                  items={items}
                  actions={actions}
                  project={activeProject}
                  revision={revision}
                  events={events}
                  refreshedAt={overview.generated_at}
                  canOperate={canOperate}
                  onChange={refreshSnapshot}
                  linkedTask={locationState.task}
                  draftKey={locationState.draft}
                  proposalKey={locationState.proposal}
                />
              ) : (
                <>
                  <div className="mobile-page-controls">{attentionButton}</div>
                  <Projects
                    overview={overview}
                    oldest={latest}
                    attention={attention}
                    revision={revision}
                    canOperate={canOperate}
                    onChange={refreshSnapshot}
                  />
                </>
              ))}
            {page.id === "activity" && available && (
              <>
                <LiveControls />
                <ActivityPage
                  ready
                  demo={demo}
                  events={events}
                  projects={projects}
                  reminders={reminders}
                />
              </>
            )}
            {page.id === "memory" && available && (
              <MemoryDrillView
                projects={projects}
                canOperate={canOperate}
                decisions={items}
                revision={revision}
                onChange={refreshSnapshot}
              />
            )}
          </main>
        </div>
        {toast && (
          <div
            className="toast surface"
            onMouseEnter={() => window.clearTimeout(toastTimer.current)}
            onMouseLeave={scheduleToast}
          >
            <span role="status">
              {toast.text}
              {toast.approval && " · " + toast.approval.message}
            </span>
            {toast.href && (
              <a href={toast.href} onClick={() => setToast(undefined)}>
                查看
              </a>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
