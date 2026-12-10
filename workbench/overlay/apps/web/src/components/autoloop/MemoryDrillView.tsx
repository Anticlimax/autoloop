import { Tabs } from "@base-ui/react/tabs";
import { ArrowUpRight, BookOpen, GitCompareArrows, Layers3, Wrench } from "lucide-react";
import { useEffect, useState } from "react";

import { createMarkdownRenderer } from "../chat/markdownRenderer";
import { Button } from "../ui/button";
import { Collapsible, CollapsiblePanel, CollapsibleTrigger } from "../ui/collapsible";
import { useAutoLoop } from "./api";
import { businessText, type Decision, type Project } from "./model";
import { taskHref } from "./Projects";
import { autoLoopJson } from "./transport";
import { Dot, SelectMenu, Skeleton } from "./ui";

const tabs = [
  { id: "rules", label: "项目规则", icon: BookOpen },
  { id: "memory", label: "项目记忆", icon: Layers3 },
  { id: "skills", label: "技能", icon: Wrench },
  { id: "proposals", label: "进化提案", icon: GitCompareArrows },
] as const;

const proposalActions = {
  adopt: { status: "adopted", message: "已采纳这项改动。" },
  dismiss: { status: "dismissed", message: "已忽略这项改动。" },
  forget: { status: "rolled_back", message: "已忘却这项改动。" },
} as const;

type ProposalAction = keyof typeof proposalActions;

interface Proposal {
  id: string;
  status: string;
  kind?: string;
  title?: string | null;
  summary?: string | null;
  diff: string[];
  sources?: Array<{ task_id: string | null }>;
}

interface SkillDocument {
  slug: string;
  title: string;
  summary: string;
  content: string;
}

interface MemorySnapshot {
  soul: string | null;
  memory: string | null;
  skills?: string[];
  skill_docs?: SkillDocument[];
  proposals: Proposal[];
}

const renderer = createMarkdownRenderer({
  markdown: {
    math: false,
    breaks: false,
    escapeHtml: true,
    insights: false,
    extensions: {},
  },
  components: {},
  urlTransform: (url) => (/^(?![a-z][a-z0-9+.-]*:)|^(?:https?|mailto):/i.test(url) ? url : ""),
});

function stripHtmlComments(source: string) {
  return source.replace(/<!--[\s\S]*?-->/g, "");
}

function ProjectDocument({
  source,
  slug,
  embedded = false,
}: {
  source: string;
  slug: string;
  embedded?: boolean;
}) {
  const text = source.replaceAll(
    /([A-Z][A-Z0-9]+-\d+)（卡片引用 ([\w-]{1,100})）/g,
    (_, label: string, key: string) => `[${label}](${taskHref(slug, key)})`,
  );
  const parsed = renderer.parse(text);
  useEffect(() => {
    renderer.remember(text, parsed);
  }, [text, parsed]);

  return (
    <article
      className={`chat-markdown memory-document ${embedded ? "memory-document-embedded" : "surface"}`}
    >
      {renderer.element(parsed)}
    </article>
  );
}

const proposalStatuses: Record<string, { label: string; tone: string }> = {
  pending: { label: "待确认", tone: "warning" },
  applying: { label: "正在采纳", tone: "info" },
  adopted: { label: "已采纳", tone: "success" },
  reverting: { label: "正在忘却", tone: "info" },
  rolled_back: { label: "已忘却", tone: "neutral" },
  superseded: { label: "已过时", tone: "neutral" },
};

function Status({ label, tone }: { label: string; tone: string }) {
  return (
    <span className="memory-status">
      <Dot tone={tone} />
      {label}
    </span>
  );
}

function diffTitle(lines: string[]) {
  return stripHtmlComments(lines.join("\n"))
    .split("\n")
    .filter((line) => !line.startsWith("@@"))
    .map((line) =>
      line
        .replace(/^[+ -]/, "")
        .trim()
        .replace(/^(?:#{1,6}|[-*])\s+/, ""),
    )
    .find(Boolean);
}

function ProposalCard({
  proposal,
  slug,
  canOperate,
  decision,
  busy,
  onDecide,
}: {
  proposal: Proposal;
  slug: string;
  canOperate: boolean;
  decision: Decision | undefined;
  busy: boolean;
  onDecide: (action: ProposalAction) => void;
}) {
  const status = proposalStatuses[proposal.status] ?? { label: "已处理", tone: "neutral" };
  const hasFileHeader =
    proposal.diff[0]?.startsWith("--- ") && proposal.diff[1]?.startsWith("+++ ");
  const lines = hasFileHeader ? proposal.diff.slice(2) : proposal.diff;
  const isSkill = proposal.kind === "skill";
  const skillSlug =
    isSkill && hasFileHeader
      ? /^\+\+\+ b\/skills\/([^/]+)\/SKILL\.md\s*$/.exec(proposal.diff[1] ?? "")?.[1]
      : undefined;
  // A new skill arrives as a unified diff against /dev/null, so its additions contain the entire file.
  const skillContent =
    isSkill && proposal.diff[0]?.trimEnd() === "--- /dev/null"
      ? lines
          .filter((line) => line.startsWith("+"))
          .map((line) => line.slice(1))
          .join("")
      : undefined;
  const title =
    proposal.title?.trim() ||
    diffTitle(lines) ||
    businessText(decision?.task_title ?? null, "进化提案");
  const sourceKeys = new Set(
    proposal.sources?.flatMap(({ task_id }) => (task_id ? [task_id] : [])),
  );

  return (
    <article className="surface memory-proposal">
      <header className="memory-card-header">
        <div>
          {isSkill && <span className="memory-skill-badge">技能提案</span>}
          <h3>{title}</h3>
          {skillSlug && (
            <p>
              写入技能 <code>{skillSlug}</code>
            </p>
          )}
          {proposal.summary?.trim() && <p>{proposal.summary}</p>}
        </div>
        <Status {...status} />
      </header>
      {skillContent ? (
        <pre className="memory-skill-content" aria-label="拟写入的技能全文">
          <code>{skillContent}</code>
        </pre>
      ) : (
        lines.length > 0 && (
          <pre className="memory-diff" aria-label="改动对比">
            <code>
              {lines.map((raw, index) => {
                const line = raw.replace(/\r?\n$/, "");
                const tone = line.startsWith("+")
                  ? "added"
                  : line.startsWith("-")
                    ? "removed"
                    : line.startsWith("@@")
                      ? "hunk"
                      : undefined;
                return (
                  // oxlint-disable-next-line react/no-array-index-key -- A proposal's diff lines are immutable and can repeat.
                  <span key={index} data-tone={tone}>
                    {line}
                  </span>
                );
              })}
            </code>
          </pre>
        )
      )}
      {sourceKeys.size > 0 && (
        <div className="memory-sources">
          <span>来源任务</span>
          {[...sourceKeys].map((key, index) => (
            <a key={key} href={taskHref(slug, key)}>
              {sourceKeys.size === 1 ? "查看任务" : `查看任务 ${index + 1}`}
              <ArrowUpRight size={13} aria-hidden="true" />
            </a>
          ))}
        </div>
      )}
      {canOperate && proposal.status === "pending" && (
        <footer className="memory-card-actions">
          <Button variant="outline" size="sm" disabled={busy} onClick={() => onDecide("adopt")}>
            采纳
          </Button>
          <Button variant="ghost" size="sm" disabled={busy} onClick={() => onDecide("dismiss")}>
            忽略
          </Button>
        </footer>
      )}
      {canOperate && proposal.status === "adopted" && (
        <footer className="memory-card-actions">
          <Button variant="outline" size="sm" disabled={busy} onClick={() => onDecide("forget")}>
            忘却
          </Button>
        </footer>
      )}
    </article>
  );
}

function SkillCard({ skill, projectSlug }: { skill: SkillDocument; projectSlug: string }) {
  const body = skill.content.replace(/^---[ \t]*\r?\n(?:.*\r?\n)*?---[ \t]*(?:\r?\n|$)/, "");
  return (
    <article className="surface memory-skill">
      <header className="memory-card-header">
        <div>
          <h3>{skill.title || skill.slug}</h3>
          {skill.summary && <p>{skill.summary}</p>}
        </div>
      </header>
      {body.trim() ? (
        <Collapsible>
          <CollapsibleTrigger render={<Button variant="outline" size="sm" />}>
            技能全文
          </CollapsibleTrigger>
          <CollapsiblePanel animate={false}>
            <ProjectDocument source={body} slug={projectSlug} embedded />
          </CollapsiblePanel>
        </Collapsible>
      ) : (
        <p>技能全文暂不可用。</p>
      )}
    </article>
  );
}

export function MemoryDrillView({
  projects,
  canOperate,
  decisions,
  revision,
  onChange,
}: {
  projects: Pick<Project, "slug" | "name">[];
  canOperate: boolean;
  decisions: Decision[];
  revision: number;
  onChange: () => void;
}) {
  const [selection, setSelection] = useState("");
  const slug = projects.find((project) => project.slug === selection)?.slug ?? projects[0]?.slug;

  if (!slug) return <p>先接入一个项目。</p>;

  return (
    <Tabs.Root className="memory-view" defaultValue="rules">
      <div className="memory-toolbar">
        <SelectMenu
          label="切换记忆项目"
          value={slug}
          options={projects.map((project) => ({
            value: project.slug,
            label: businessText(project.name, "项目"),
          }))}
          onChange={setSelection}
        />
        <div className="memory-tab-scroll">
          <Tabs.List className="memory-tabs" aria-label="记忆与技能">
            {tabs.map(({ id, label, icon: Icon }) => (
              <Tabs.Tab className="memory-tab" key={id} value={id}>
                <Icon size={15} aria-hidden="true" />
                {label}
              </Tabs.Tab>
            ))}
          </Tabs.List>
        </div>
      </div>
      <MemoryPanels
        key={slug}
        slug={slug}
        canOperate={canOperate}
        decisions={decisions}
        revision={revision}
        onChange={onChange}
      />
    </Tabs.Root>
  );
}

function MemoryPanels({
  slug,
  canOperate,
  decisions,
  revision,
  onChange,
}: {
  slug: string;
  canOperate: boolean;
  decisions: Decision[];
  revision: number;
  onChange: () => void;
}) {
  const { fetch } = useAutoLoop();
  const [data, setData] = useState<MemorySnapshot>();
  const [error, setError] = useState(false);
  const [retry, setRetry] = useState(0);
  const [mutating, setMutating] = useState(false);
  const [message, setMessage] = useState<{ text: string; error?: boolean }>();
  const [dismissed, setDismissed] = useState<string[]>([]);
  const path = `/projects/${encodeURIComponent(slug)}/memory`;

  useEffect(() => {
    const controller = new AbortController();
    void autoLoopJson<MemorySnapshot>(fetch, path, undefined, controller.signal)
      .then((snapshot) => {
        if (controller.signal.aborted) return;
        setData(snapshot);
        setError(false);
      })
      .catch(() => {
        if (!controller.signal.aborted) setError(true);
      });
    return () => controller.abort();
  }, [fetch, path, retry, revision]);

  async function decide(proposal: Proposal, action: ProposalAction) {
    if (mutating) return;
    setMutating(true);
    setMessage(undefined);
    try {
      const { status, message } = proposalActions[action];
      const receipt = await autoLoopJson<{
        adopted?: boolean;
        dismissed?: boolean;
        rolled_back?: boolean;
      }>(fetch, `${path}/${encodeURIComponent(proposal.id)}/decide`, { action });
      if (receipt[status] !== true) throw new Error("未收到项目资产更新回执。");
      if (action === "dismiss") {
        setDismissed((ids) => [...ids, proposal.id]);
      } else {
        setData(
          (current) =>
            current && {
              ...current,
              proposals: current.proposals.map((item) =>
                item.id === proposal.id ? { ...item, status } : item,
              ),
            },
        );
      }
      setMessage({ text: message });
      onChange();
    } catch (cause) {
      setMessage({
        text: cause instanceof Error ? cause.message : "项目资产更新未完成。",
        error: true,
      });
    } finally {
      setMutating(false);
    }
  }

  const notice = error ? (
    <div className="surface memory-empty" role="status">
      <p>{data ? "暂时无法刷新，当前显示上次读取的内容。" : "暂时无法读取这个项目的资料。"}</p>
      <Button variant="outline" size="sm" onClick={() => setRetry((value) => value + 1)}>
        重试
      </Button>
    </div>
  ) : !data ? (
    <Skeleton count={1} />
  ) : null;
  function renderProposal(proposal: Proposal) {
    const decision = decisions.find(
      (item) => item.project_slug === slug && item.gate_id === `memory-${proposal.id}`,
    );
    return (
      <ProposalCard
        key={proposal.id}
        proposal={proposal}
        slug={slug}
        canOperate={canOperate}
        decision={decision}
        busy={mutating}
        onDecide={(action) => void decide(proposal, action)}
      />
    );
  }
  const soul = stripHtmlComments(data?.soul ?? "");
  const memory = stripHtmlComments(data?.memory ?? "");
  const proposals =
    data?.proposals.filter(
      (proposal) => proposal.status !== "dismissed" && !dismissed.includes(proposal.id),
    ) ?? [];
  const adopted = proposals.filter((proposal) => proposal.status === "adopted");
  const skills = new Map(data?.skill_docs?.map((skill) => [skill.slug, skill]));
  for (const slug of data?.skills ?? []) {
    if (!skills.has(slug)) skills.set(slug, { slug, title: slug, summary: "", content: "" });
  }

  return (
    <>
      <Tabs.Panel className="memory-panel" value="rules">
        {notice}
        {data &&
          (soul.trim() ? (
            <ProjectDocument source={soul} slug={slug} />
          ) : (
            <p className="surface memory-empty">暂无项目规则。</p>
          ))}
      </Tabs.Panel>
      <Tabs.Panel className="memory-panel" value="memory">
        {notice}
        {message && <p role={message.error ? "alert" : "status"}>{message.text}</p>}
        {data &&
          (memory.trim() ? (
            <ProjectDocument source={memory} slug={slug} />
          ) : (
            <p className="surface memory-empty">暂无项目记忆。</p>
          ))}
        {adopted.length > 0 && (
          <section className="memory-list" aria-label="已采纳的项目资产改动">
            <h2>已采纳的改动</h2>
            {adopted.map(renderProposal)}
          </section>
        )}
      </Tabs.Panel>
      <Tabs.Panel className="memory-panel" value="skills">
        {notice}
        {data &&
          (skills.size ? (
            <div className="memory-list">
              {[...skills.values()].map((skill) => (
                <SkillCard key={skill.slug} skill={skill} projectSlug={slug} />
              ))}
            </div>
          ) : (
            <p className="surface memory-empty">
              暂无已采纳的项目技能。当任务出现可复用的排障或联调流程时，系统会在「进化提案」中提炼为技能供你采纳。
            </p>
          ))}
      </Tabs.Panel>
      <Tabs.Panel className="memory-panel" value="proposals">
        {notice}
        {message && <p role={message.error ? "alert" : "status"}>{message.text}</p>}
        {data &&
          (proposals.length ? (
            <div className="memory-list">{proposals.map(renderProposal)}</div>
          ) : (
            <p className="surface memory-empty">暂无进化提案。</p>
          ))}
      </Tabs.Panel>
    </>
  );
}
