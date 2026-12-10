import { useState } from "react";
import { Bell, Check, ChevronDown } from "lucide-react";
import { Collapsible, CollapsiblePanel, CollapsibleTrigger } from "../ui/collapsible";
import { activityRounds, useActivityFeed, type ActivityRound } from "./activityFeed";
import { activityStorageKey, useAutoLoop } from "./api";
import type { Event } from "./demo";
import { businessText, count, eventTones, type ActivityEvent, type Project } from "./model";
import { boardHref, taskHref } from "./Projects";
import type { Reminders } from "./reminders";
import { Dot, Empty, Filters, Skeleton } from "./ui";

const reminderState: Record<Reminders["status"], string> = {
  off: "未开启",
  on: "已开启",
  blocked: "被拦截",
  unsupported: "不可用",
};

export function ReminderLink({
  reminders,
  mobile,
  pending,
}: {
  reminders: Reminders;
  mobile?: boolean;
  pending?: boolean;
}) {
  const label = reminders.native ? "macOS 通知" : "浏览器提醒";
  return (
    <a
      href="#/activity"
      className={mobile ? "icon-button mobile-bell" : `reminder-short ${reminders.status}`}
      aria-label={`${label}：${reminderState[reminders.status]}`}
    >
      <Bell size={16} strokeWidth={1.5} />
      {mobile && pending && <Dot tone="danger" />}
      {!mobile && (
        <>
          <span>{label}</span>
          <small>{reminderState[reminders.status]}</small>
        </>
      )}
    </a>
  );
}

function ReminderRow({ status, help, toggle, native, openSettings }: Reminders) {
  const label = native
    ? `macOS 通知：${reminderState[status]}`
    : {
        off: "浏览器提醒：未开启",
        on: "浏览器提醒：已开启 · 仅紧急项",
        blocked: "浏览器提醒被浏览器拦截",
        unsupported: "当前浏览器无法使用通知",
      }[status];
  return (
    <div className="reminder-area">
      <div
        className={`reminder-row ${status}`}
        data-autoloop-reminder={native ? "macos" : undefined}
      >
        <Bell size={16} strokeWidth={1.5} />
        <span>{label}</span>
        <button
          className="text-button"
          onClick={() => void toggle()}
          aria-expanded={
            !native && (status === "blocked" || status === "unsupported") ? help : undefined
          }
        >
          {status === "on" ? "关闭" : status === "off" ? "开启" : native ? "系统设置" : "如何开启"}
        </button>
        {native && status !== "unsupported" && (
          <button className="text-button" onClick={openSettings}>
            系统设置
          </button>
        )}
      </div>
      {!native && help && (
        <ol className="reminder-help">
          <li>打开支持通知的浏览器，点击地址栏左侧的网站信息图标。</li>
          <li>打开网站设置，找到通知。</li>
          <li>选择允许，再回到工作台开启提醒。</li>
        </ol>
      )}
    </div>
  );
}

function dateLabel(daysAgo: number) {
  const date = new Date();
  const year = date.getFullYear();
  date.setDate(date.getDate() - daysAgo);
  const formatted = new Intl.DateTimeFormat("zh-CN", {
    ...(date.getFullYear() !== year ? { year: "numeric" } : {}),
    month: "long",
    day: "numeric",
  }).format(date);
  return {
    date: formatted,
    heading:
      daysAgo === 0 ? "今天 · " + formatted : daysAgo === 1 ? "昨天 · " + formatted : formatted,
  };
}

const localTime = new Intl.DateTimeFormat("zh-CN", {
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
});
const localStepTime = new Intl.DateTimeFormat("zh-CN", {
  month: "numeric",
  day: "numeric",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hourCycle: "h23",
});

type TimelineRow = Omit<Event, "tone"> & {
  tone: (typeof eventTones)[ActivityEvent["type"]];
  occurredAt?: string;
  projectName?: string;
  linkedTask?: string;
  status?: string;
  steps?: ActivityEvent[];
  unreadIds?: string[];
};

function liveRow(round: ActivityRound, unread: Set<string>): TimelineRow {
  const { latest: event, steps } = round;
  const date = new Date(event.occurred_at);
  const today = new Date();
  const day = (value: Date) => Date.UTC(value.getFullYear(), value.getMonth(), value.getDate());
  return {
    id: event.event_id,
    slug: event.project_slug,
    projectName: event.project_name,
    linkedTask: event.task_key,
    title: event.task_title || event.title || "项目进展",
    status: event.title,
    detail: event.summary,
    daysAgo: (day(today) - day(date)) / 86400000,
    time: localTime.format(date),
    occurredAt: event.occurred_at,
    unreadIds: steps.flatMap((step) => (unread.has(step.event_id) ? [step.event_id] : [])),
    tone: eventTones[event.type],
    steps,
  };
}

function elapsed(steps: ActivityEvent[]) {
  const start = steps.find((step) => step.type === "started");
  const first = start ?? steps[0];
  const last = steps.at(-1);
  if (!first || !last || first === last) return;
  const seconds = Math.max(
    0,
    Math.floor((Date.parse(last.occurred_at) - Date.parse(first.occurred_at)) / 1000),
  );
  const duration =
    seconds >= 3600
      ? `${Math.floor(seconds / 3600)} 小时 ${Math.floor((seconds % 3600) / 60)} 分`
      : seconds >= 60
        ? `${Math.floor(seconds / 60)} 分 ${seconds % 60} 秒`
        : seconds > 0
          ? `${seconds} 秒`
          : "不足 1 秒";
  return `${start ? "执行用时" : "记录跨度"} ${duration}`;
}

function ActivityRow({
  event,
  date,
  name,
  unread,
  open,
  setOpen,
  mark,
}: {
  event: TimelineRow;
  date: string;
  name?: string | undefined;
  unread: string[];
  open: boolean;
  setOpen: (open: boolean) => void;
  mark: (ids: string[]) => void;
}) {
  const duration = event.steps && elapsed(event.steps);
  const time = (
    <time dateTime={event.occurredAt}>
      {date}
      {event.time}
    </time>
  );
  const status = event.status ?? event.detail;
  return (
    <article>
      <Collapsible open={open} onOpenChange={setOpen}>
        <div className={`timeline-row ${unread.length ? "unread" : ""}`}>
          <Dot tone={event.tone} />
          {event.steps ? (
            <CollapsibleTrigger data-timeline-toggle="">
              <span className="timeline-title truncate">{event.title}</span>
              {status && <span className="timeline-status">{status}</span>}
              <ChevronDown size={15} aria-hidden="true" />
            </CollapsibleTrigger>
          ) : (
            <div className="timeline-copy">
              <h3 className="truncate">{event.title}</h3>
              {status && <p className="truncate">{status}</p>}
            </div>
          )}
          <div className="timeline-meta">
            {event.slug && name ? (
              <a href={boardHref(event.slug)}>
                <span>{businessText(name)}</span>
                {time}
              </a>
            ) : (
              time
            )}
            {duration && <span className="timeline-duration">{duration}</span>}
          </div>
          {unread.length > 0 && (
            <button
              className="icon-button mark-read"
              aria-label={`标为已读：${event.title}`}
              onClick={() => mark(unread)}
            >
              <Check size={16} />
            </button>
          )}
        </div>
        {event.steps && (
          <CollapsiblePanel animate={false} data-timeline-details="">
            {event.linkedTask && event.slug && (
              <a className="timeline-task-link" href={taskHref(event.slug, event.linkedTask)}>
                打开任务
              </a>
            )}
            <ol className="timeline-steps">
              {event.steps.map((step) => (
                <li key={step.event_id}>
                  <Dot tone={eventTones[step.type]} />
                  <span>
                    <strong>{step.title}</strong>
                    {step.summary && <span> · {step.summary}</span>}
                  </span>
                  <time dateTime={step.occurred_at}>
                    {localStepTime.format(new Date(step.occurred_at))}
                  </time>
                </li>
              ))}
            </ol>
          </CollapsiblePanel>
        )}
      </Collapsible>
    </article>
  );
}

export function ActivityPage({
  demo,
  events,
  projects,
  ready,
  reminders,
}: {
  demo: boolean;
  events: Event[];
  projects: Project[];
  ready: boolean;
  reminders: Reminders;
}) {
  const { apiRoot } = useAutoLoop();
  const filterKey = activityStorageKey(apiRoot, "filter");
  const [filter, setFilter] = useState(() =>
    demo ? "" : (sessionStorage.getItem(filterKey) ?? ""),
  );
  const [limit, setLimit] = useState(6);
  const [expanded, setExpanded] = useState<Set<string>>(() => new Set());
  const [demoRead, setDemoRead] = useState<Set<string>>(() => {
    try {
      return new Set(JSON.parse(sessionStorage.getItem("autoloop-demo-read") ?? "[]"));
    } catch {
      return new Set();
    }
  });
  const live = useActivityFeed(filter, !demo);
  const read = demo ? demoRead : live.read;
  function select(value: string) {
    setFilter(value);
    setLimit(6);
    if (!demo) sessionStorage.setItem(filterKey, value);
  }
  function mark(ids: string[]) {
    if (!demo) return live.mark(ids);
    setDemoRead((previous) => {
      const next = new Set([...previous, ...ids]);
      sessionStorage.setItem("autoloop-demo-read", JSON.stringify([...next]));
      return next;
    });
  }
  const { feed } = live;
  const matching: TimelineRow[] = demo
    ? events
        .filter((event) => !filter || event.slug === filter)
        .sort((a, b) => a.daysAgo - b.daysAgo || b.time.localeCompare(a.time))
    : feed
      ? activityRounds(feed.events).map((round) => liveRow(round, feed.unread))
      : [];
  const unreadByRow = new Map(
    matching.map((event) => [
      event.id,
      (event.unreadIds ?? (event.unread ? [event.id] : [])).filter((id) => !read.has(id)),
    ]),
  );
  const unread = [...unreadByRow.values()].filter((ids) => ids.length > 0);
  const groups = new Map<number, TimelineRow[]>();
  for (const event of demo ? matching.slice(0, limit) : matching) {
    const rows = groups.get(event.daysAgo);
    if (rows) rows.push(event);
    else groups.set(event.daysAgo, [event]);
  }
  return (
    <div className="activity-page">
      <div className="activity-toolbar">
        {ready && projects.length > 0 && (
          <Filters projects={projects} value={filter} set={select} />
        )}
        <ReminderRow {...reminders} />
      </div>
      {!demo && live.problem && live.feed && (
        <p className="refresh-status" role="status">
          暂时无法刷新动态，当前显示上次载入的内容。
          <button className="text-button" onClick={live.refresh}>
            重新连接
          </button>
        </p>
      )}
      {!ready || (!demo && !live.feed && !live.problem) ? (
        <Skeleton count={6} kind="timeline-skeleton" />
      ) : !demo && !live.feed ? (
        <Empty heading="暂时无法载入动态">
          <div className="empty-actions">
            <button className="outline-button" onClick={live.refresh}>
              重新连接
            </button>
          </div>
        </Empty>
      ) : !matching.length ? (
        <Empty heading={filter ? "这个项目还没有动态" : "当前还没有动态"}>
          {filter && (
            <button className="text-button" onClick={() => select("")}>
              查看全部
            </button>
          )}
        </Empty>
      ) : (
        <>
          <div className="activity-summary">
            今天 {count(matching.filter((event) => event.daysAgo === 0).length)} 条
            {unread.length > 0 && ` · ${count(unread.length)} 条未读`}
          </div>
          {[...groups].map(([daysAgo, rows], index) => {
            const label = dateLabel(daysAgo);
            return (
              <section className="timeline" key={daysAgo} aria-label={label.heading}>
                <header className="timeline-header">
                  <h2>{label.heading}</h2>
                  {index === 0 && unread.length > 0 && (
                    <button className="text-button" onClick={() => mark(unread.flat())}>
                      标记全部已读
                    </button>
                  )}
                </header>
                {rows.map((event) => {
                  const name =
                    event.projectName ||
                    projects.find((project) => project.slug === event.slug)?.name;
                  return (
                    <ActivityRow
                      key={event.steps?.[0]?.event_id ?? event.id}
                      event={event}
                      date={daysAgo !== 0 ? label.date + " " : ""}
                      name={name}
                      unread={unreadByRow.get(event.id) ?? []}
                      open={event.steps?.some((step) => expanded.has(step.event_id)) ?? false}
                      setOpen={(open) =>
                        setExpanded((previous) => {
                          const next = new Set(previous);
                          if (open) next.add(event.id);
                          else for (const step of event.steps ?? []) next.delete(step.event_id);
                          return next;
                        })
                      }
                      mark={mark}
                    />
                  );
                })}
              </section>
            );
          })}
          {(demo ? matching.length > limit : live.feed?.before) && (
            <button
              className="text-button load-earlier"
              disabled={live.loadingMore}
              onClick={() => (demo ? setLimit(limit + 6) : live.earlier())}
            >
              {live.loadingMore ? "正在加载" : "加载更早的动态"}
            </button>
          )}
        </>
      )}
    </div>
  );
}
