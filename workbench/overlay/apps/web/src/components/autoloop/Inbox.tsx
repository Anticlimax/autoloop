import { useState, type KeyboardEvent } from "react";
import { ArrowRight, Check, ChevronDown, Plus, Star } from "lucide-react";
import { approvalMessage, pendingPhase, type DecisionActions } from "./decisions";
import { demoCard, demoItems } from "./demo";
import { businessText, count, health, waiting, type Decision, type Project } from "./model";
import { Dot, Empty, SelectMenu, useSkeletonDelay } from "./ui";

export function DecisionCard({
  item,
  project,
  primary,
  actions,
  demo,
  inline = false,
}: {
  item: Decision;
  project?: Project | undefined;
  primary: boolean;
  actions: DecisionActions;
  demo: boolean;
  inline?: boolean;
}) {
  const [noteOpen, setNoteOpen] = useState(false);
  const [note, setNote] = useState("");
  const [selection, setSelection] = useState("");
  const stored = !demo && pendingPhase(item);
  const phase = actions.phases[item.gate_id] ?? (stored || undefined);
  const busy = phase?.kind === "submitting";
  const result = phase?.kind === "success" || phase?.kind === "leaving";
  const approval = result && approvalMessage(phase);
  const failed = phase?.kind === "failed";
  const conflict = phase?.kind === "conflict";
  const locked = failed && phase.locked;
  const details = demo ? demoCard[item.gate_id as keyof typeof demoCard] : undefined;
  const options = [...item.options].sort((a, b) => {
    if (details?.danger && (a.key === details.danger || b.key === details.danger)) {
      return Number(a.key === details.danger) - Number(b.key === details.danger);
    }
    return Number(b.recommended) - Number(a.recommended);
  });
  const chosen = options.find((option) => option.key === selection) ?? options[0];
  const retry = failed ? phase.retry : undefined;
  const title = businessText(item.task_title, "待确认事项");
  const name = businessText(item.project_name, "项目");
  const summary = [...businessText(item.summary)].slice(0, 60).join("");
  const reason = businessText(item.why_now);
  const elapsed = waiting(item.waiting_minutes);
  const minutes = item.waiting_minutes ?? 0;
  const validOptions =
    options.length >= 2 &&
    options.length <= 3 &&
    options.every((option) => option.key && option.label) &&
    new Set(options.map((option) => option.key)).size === options.length;
  const canAct =
    Boolean(item.task_title && item.project_name) &&
    validOptions &&
    !busy &&
    !result &&
    !conflict &&
    !locked;

  function keyboard(event: KeyboardEvent<HTMLElement>) {
    const target = event.target as HTMLElement;
    if (target.matches("input, textarea, select")) return;
    if (
      ["j", "k", "ArrowUp", "ArrowDown"].includes(event.key) &&
      !event.altKey &&
      !event.ctrlKey &&
      !event.metaKey
    ) {
      const cards = Array.from(document.querySelectorAll<HTMLElement>(".decision-card"));
      const position = cards.indexOf(event.currentTarget);
      const forward = event.key === "j" || event.key === "ArrowDown";
      const next = cards[position + (forward ? 1 : -1)];
      if (next) {
        event.preventDefault();
        next.focus();
      }
    }
    if (!canAct || event.altKey || event.ctrlKey || event.metaKey) return;
    const position = ["1", "2", "3"].indexOf(event.key);
    if (position >= 0 && options[position]) {
      event.preventDefault();
      setSelection(options[position].key);
      event.currentTarget.focus({ preventScroll: true });
    }
    if (event.key === "Enter" && target === event.currentTarget && chosen) {
      event.preventDefault();
      void actions.submit(item, chosen, note);
    }
  }

  return (
    <div className={`decision-slot ${phase?.kind === "leaving" ? "leaving" : ""}`}>
      <div className="decision-track">
        <article
          role="article"
          aria-label={title}
          aria-busy={busy}
          tabIndex={0}
          onKeyDown={keyboard}
          className={`decision-card surface ${result ? "confirmed" : ""} ${failed ? "failed" : ""} ${conflict ? "conflict" : ""}`}
        >
          <div className="decision-meta">
            <Dot tone={project && health[project.health].tone} />
            <span className="truncate">{name}</span>
            {elapsed && (
              <span className={`wait ${minutes > 120 ? "danger" : minutes >= 30 ? "warning" : ""}`}>
                {elapsed === "刚刚" ? elapsed : "等待 " + elapsed}
              </span>
            )}
            {details && (
              <span className="step">
                步骤 {details.step}/{details.steps}
                <span className="step-bars" aria-hidden="true">
                  {Array.from({ length: details.steps }, (_, index) => (
                    <i
                      key={index}
                      className={
                        index === details.step - 1 ? "current" : index < details.step ? "past" : ""
                      }
                    />
                  ))}
                </span>
              </span>
            )}
          </div>
          <h2 className="clamp">{title}</h2>
          {summary && <p className="decision-summary clamp">{summary}</p>}
          {reason && (
            <div className="reason">
              <span>为什么现在</span>
              <p>{reason}</p>
            </div>
          )}

          <div className="decision-feedback">
            {result ? (
              <div className="confirmation" role="status">
                <Check size={16} aria-hidden="true" />
                <span>
                  {phase.outcome === "deferred" ? "已记录暂缓：" : "已拍板："}
                  {businessText(phase.label, "已选方案")}
                  {approval && " · " + approval}
                  {phase.outcome === "approved" && demo && inline && " · 已移入待验收"}
                </span>
              </div>
            ) : conflict ? (
              <div className="confirmation conflict-message" role="status">
                <span>这件事的状态已变化，请查看最新进展。</span>
                <button className="text-button" onClick={() => actions.dismiss(item)}>
                  移除
                </button>
              </div>
            ) : null}
            <div className="decision-controls" inert={result || conflict}>
              {validOptions ? (
                <div
                  className="decision-options"
                  role="radiogroup"
                  aria-label="拍板选项"
                  data-busy={busy}
                >
                  {options.map((option, index) => {
                    const recommended = index === 0 && option.recommended;
                    const submitting = busy && (recommended || index === 0);
                    return (
                      <button
                        type="button"
                        role="radio"
                        key={option.key}
                        aria-checked={chosen?.key === option.key}
                        disabled={!canAct}
                        className={`option ${recommended && primary ? "recommended" : ""} ${option.key === details?.danger ? "danger-option" : ""} ${selection === option.key ? "selected" : ""}`}
                        onClick={() => void actions.submit(item, option, note)}
                      >
                        <span className="option-label" aria-hidden={submitting || undefined}>
                          {recommended && (
                            <span className="recommend-mark">
                              <Star size={12} />
                              推荐
                            </span>
                          )}
                          {option.label}
                        </span>
                        {submitting && (
                          <span className="option-progress">
                            <span className="spinner" aria-hidden="true" />
                            正在提交…
                          </span>
                        )}
                      </button>
                    );
                  })}
                </div>
              ) : (
                <p className="decision-error">这件事的选项暂时无法显示。</p>
              )}
              {validOptions && !locked && (
                <div className="decision-note">
                  <button
                    type="button"
                    className="text-button"
                    disabled={busy}
                    aria-expanded={noteOpen}
                    onClick={() => setNoteOpen(!noteOpen)}
                  >
                    <Plus size={16} />
                    补充一句（可选）
                  </button>
                  {noteOpen && (
                    <div className="note-input">
                      <input
                        aria-label="补充说明"
                        maxLength={140}
                        placeholder="给执行方的一句话说明，最多 140 字"
                        value={note}
                        disabled={busy}
                        onChange={(event) => setNote(event.target.value)}
                      />
                      <span>{note.length}/140</span>
                    </div>
                  )}
                </div>
              )}
              {(details || (validOptions && !locked)) && (
                <div className="decision-footer">
                  {details && <span>提交后立即继续 · 预计 {details.minutes} 分钟</span>}
                  {validOptions && !locked && (
                    <span className="shortcuts" aria-label="按数字键选择，再按回车提交">
                      {options.map((option, index) => (
                        <kbd key={option.key}>{index + 1}</kbd>
                      ))}
                    </span>
                  )}
                </div>
              )}
            </div>
          </div>
          {failed && (
            <div className="decision-error" role="status">
              {phase.message}
              {retry && (
                <button
                  className="text-button"
                  onClick={() => void actions.retry(item, retry, note)}
                >
                  重试
                </button>
              )}
            </div>
          )}
        </article>
      </div>
    </div>
  );
}

export function InboxLoading({ demo }: { demo: boolean }) {
  const shown = useSkeletonDelay();
  return (
    <div className="inbox inbox-loading" role="status" aria-busy="true" aria-label="正在加载">
      {shown && (
        <div aria-hidden="true">
          <div className="mobile-filters filters">
            <div className="pill skeleton-block" />
          </div>
          <div className="group-heading">
            <i className="skeleton-block" />
          </div>
          {Array.from({ length: 3 }, (_, index) => (
            <div className="decision-slot" key={index}>
              <div className="decision-track">
                <div className="decision-card surface skeleton-card">
                  <div className="decision-meta">
                    <i className="skeleton-block" />
                  </div>
                  <i className="skeleton-block skeleton-title" />
                  <i className="skeleton-block skeleton-summary" />
                  {demo && index === 0 && <i className="skeleton-block skeleton-summary-mobile" />}
                  <div className="reason">
                    <i className="skeleton-block" />
                    <i className="skeleton-block" />
                    <i className="skeleton-block skeleton-mobile-reason" />
                  </div>
                  <div className="decision-options">
                    <i className="option skeleton-block" />
                    <i className="option skeleton-block" />
                    {demo && demoItems[index]?.options.length === 3 && (
                      <i className="option skeleton-block skeleton-mobile-option" />
                    )}
                  </div>
                  <div className="decision-note">
                    <i className="text-button skeleton-block" />
                  </div>
                  <div className="decision-footer">
                    <i className="skeleton-block" />
                  </div>
                </div>
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

export function InboxFilters({
  projects,
  filter,
  sort,
  onFilter,
  onSort,
}: {
  projects: ReadonlyMap<string, string>;
  filter: string;
  sort: string;
  onFilter: (value: string) => void;
  onSort: (value: string) => void;
}) {
  return (
    <div className="inbox-filters">
      <SelectMenu
        label="筛选项目"
        value={filter}
        onChange={onFilter}
        options={[
          { value: "", label: "全部项目" },
          ...Array.from(projects, ([value, name]) => ({
            value,
            label: businessText(name, "项目"),
          })),
        ]}
      />
      <SelectMenu
        label="排序"
        value={sort}
        onChange={onSort}
        options={[
          { value: "oldest", label: "等待最久" },
          { value: "recent", label: "最近开始" },
        ]}
      />
    </div>
  );
}

export function Inbox({
  items,
  projects,
  filter,
  sort,
  actions,
  demo,
  clearFilter,
}: {
  items: Decision[];
  projects: Project[];
  filter: string;
  sort: string;
  actions: DecisionActions;
  demo: boolean;
  clearFilter: () => void;
}) {
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set());
  const visible = items
    .filter((item) => !filter || item.project_slug === filter)
    .sort((a, b) => {
      const left = a.waiting_minutes;
      const right = b.waiting_minutes;
      if (left === null || right === null) return Number(left === null) - Number(right === null);
      return sort === "recent" ? left - right : right - left;
    });
  const groupByProject = new Map<string, Decision[]>();
  for (const item of visible) {
    const group = groupByProject.get(item.project_slug) ?? [];
    group.push(item);
    groupByProject.set(item.project_slug, group);
  }
  const first = visible.find((item) => !collapsed.has(item.project_slug))?.gate_id;
  if (!visible.length) {
    return (
      <div className="inbox-empty">
        <Empty heading={filter ? "这个项目暂无待拍板项" : "暂无待拍板项"}>
          <p>到项目总览查看在跑任务、待启动任务和最新进度。</p>
          <div className="empty-actions">
            <a className="workbench-primary" href="#/projects">
              查看项目和任务 <ArrowRight size={15} aria-hidden="true" />
            </a>
            {filter ? (
              <button className="text-button" type="button" onClick={clearFilter}>
                清除项目筛选
              </button>
            ) : (
              <a className="text-button" href="#/activity">
                查看执行动态
              </a>
            )}
          </div>
        </Empty>
      </div>
    );
  }

  return (
    <div className="inbox">
      {[...groupByProject].map(([slug, group]) => {
        const project = projects.find((entry) => entry.slug === slug);
        const hidden = collapsed.has(slug);
        return (
          <section
            className="decision-group"
            key={slug}
            aria-label={businessText(group[0]?.project_name ?? "", "项目")}
          >
            <div className="group-heading">
              <Dot tone={project ? health[project.health].tone : "warning"} />
              <span>{businessText(group[0]?.project_name ?? "", "项目")}</span>
              <small>{count(group.length)} 件待拍板</small>
              <button
                className="text-button"
                aria-expanded={!hidden}
                onClick={() =>
                  setCollapsed((previous) => {
                    const next = new Set(previous);
                    if (next.has(slug)) next.delete(slug);
                    else next.add(slug);
                    return next;
                  })
                }
              >
                {hidden ? "展开" : "收起"}
                <ChevronDown size={16} />
              </button>
            </div>
            {!hidden &&
              group.map((item) => (
                <DecisionCard
                  key={item.gate_id}
                  item={item}
                  project={project}
                  demo={demo}
                  actions={actions}
                  primary={item.gate_id === first}
                />
              ))}
          </section>
        );
      })}
    </div>
  );
}
