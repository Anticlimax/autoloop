import { useRef, useState } from "react";
import { ArrowUpRight } from "lucide-react";
import ChatMarkdown from "../ChatMarkdown";
import { Badge } from "../ui/badge";
import { Button } from "../ui/button";
import { Checkbox } from "../ui/checkbox";
import {
  Dialog,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogPanel,
  DialogPopup,
  DialogTitle,
  DialogTrigger,
} from "../ui/dialog";
import {
  graphProposalGroups,
  pickupLaneLabels,
  type GraphAnalysis,
  type GraphProposalAction,
} from "./model";

const states: Record<string, string> = {
  done: "报告已交付",
  failed: "分析失败",
  running: "分析中",
  starting: "正在启动",
  queued: "等待分析",
  checking: "正在保存",
  waiting: "等待会话",
  stopped: "已取消",
  review: "待查看",
};

function Report({ analysis, environmentId }: { analysis: GraphAnalysis; environmentId: string }) {
  const report = analysis.report.replace(/```json[\s\S]*?```/, "").trim();
  return (
    <div className="space-y-3">
      {report ? (
        <ChatMarkdown
          cwd={undefined}
          text={report}
          renderInsights={false}
          previewMarkdownFences={false}
          parseRawHtml={false}
        />
      ) : (
        <p className="text-sm text-muted-foreground">
          {analysis.status === "done" ? "本次分析未返回报告正文。" : "暂无报告正文。"}
        </p>
      )}
      {analysis.thread && (
        <Button
          variant="outline"
          size="sm"
          render={
            <a
              href={`/${encodeURIComponent(environmentId)}/${encodeURIComponent(analysis.thread)}`}
            />
          }
        >
          打开分析会话 <ArrowUpRight aria-hidden="true" />
        </Button>
      )}
    </div>
  );
}

function proposalTitle(action: GraphProposalAction, cardName: (key: string) => string) {
  if (action.from && action.to) {
    const verb = action.op === "remove_edge" ? "移除" : "添加";
    return `${verb} ${cardName(action.from)} → ${cardName(action.to)}`;
  }
  const subject = action.title || action.task_number || (action.task && cardName(action.task));
  if (action.op === "set_group") return `${subject || "任务"} → ${action.group || "未分组"}`;
  if ((action.op === "set_lane" || action.op === "create_task") && action.lane) {
    return `${subject || "任务"} → ${pickupLaneLabels[action.lane]}`;
  }
  if (action.op === "reopen_task" && action.target_state) {
    const lane =
      action.target_state === "Backlog"
        ? "roadmap"
        : action.target_state === "Blocked"
          ? "external_wait"
          : "run_queue";
    return `${subject || "任务"} → ${pickupLaneLabels[lane]}`;
  }
  return subject || "任务变更";
}

export function AnalysisResultsDialog({
  analysis,
  history,
  environmentId,
  revision,
  pending,
  open,
  onOpenChange,
  cardName,
  canApply,
  applying,
  onApply,
  direct = false,
}: {
  analysis: GraphAnalysis;
  history: GraphAnalysis[];
  environmentId: string;
  revision: string;
  pending: boolean;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  cardName: (key: string) => string;
  canApply: boolean;
  applying: boolean;
  onApply: (indices: number[]) => Promise<void>;
  direct?: boolean;
}) {
  const titleRef = useRef<HTMLHeadingElement>(null);
  const [excluded, setExcluded] = useState<number[]>([]);
  const actions = analysis.proposal_actions ?? [];
  const stale = analysis.revision !== revision;
  const editable = canApply && !applying && !stale && analysis.status === "done";
  const grouped = graphProposalGroups.map(({ label, operations }) => ({
    label,
    actions: actions.filter(({ op }) => (operations as readonly string[]).includes(op)),
  }));
  const unsupported = actions.filter(
    ({ op }) =>
      !graphProposalGroups.some(({ operations }) => (operations as readonly string[]).includes(op)),
  );
  const applicable = grouped.flatMap(({ actions }) =>
    actions.filter((action) => action.applicable),
  );
  const selected = applicable.filter((action) => !excluded.includes(action.index));

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      {!direct && (
        <DialogTrigger render={<Button size="xs-pill" variant="secondary" />}>
          {pending ? "梳理中…" : `查看最新梳理建议 (${actions.length})`}
        </DialogTrigger>
      )}
      <DialogPopup
        className="max-h-[85dvh] sm:max-w-3xl"
        initialFocus={() => titleRef.current ?? true}
      >
        <DialogHeader>
          <DialogTitle ref={titleRef} tabIndex={-1}>
            {direct ? "看板变更提案" : "项目分析结果"}
          </DialogTitle>
          <DialogDescription render={<div className="flex flex-wrap items-center gap-2" />}>
            <Badge
              variant={
                analysis.status === "done"
                  ? "success"
                  : analysis.status === "failed"
                    ? "error"
                    : "secondary"
              }
            >
              {direct && analysis.status === "done"
                ? "待确认"
                : (states[analysis.status] ?? analysis.status)}
            </Badge>
            {stale && <Badge variant="warning">依赖图已更新</Badge>}
          </DialogDescription>
        </DialogHeader>
        <DialogPanel>
          {(!direct || analysis.report || analysis.thread) && (
            <section className="space-y-3">
              <h3 className="text-sm font-semibold">分析报告</h3>
              <Report analysis={analysis} environmentId={environmentId} />
            </section>
          )}
          {actions.length > 0 && (
            <section className="space-y-3 border-t border-border pt-4">
              <h3 className="text-sm font-semibold">变更建议</h3>
              {grouped.map(
                ({ label, actions: group }) =>
                  group.length > 0 && (
                    <fieldset
                      key={label}
                      className="min-w-0 space-y-1 rounded-lg border border-border px-3 pb-1"
                    >
                      <legend className="px-1 text-xs font-medium text-muted-foreground">
                        {label} · {group.length}
                      </legend>
                      <div className="divide-y divide-border">
                        {group.map((action) => (
                          <label key={action.index} className="flex items-start gap-3 py-3">
                            <span className="shrink-0 pt-0.5">
                              <Checkbox
                                checked={action.applicable && !excluded.includes(action.index)}
                                disabled={!action.applicable || !editable}
                                onCheckedChange={(checked) =>
                                  setExcluded((current) =>
                                    checked
                                      ? current.filter((index) => index !== action.index)
                                      : [...current, action.index],
                                  )
                                }
                              />
                            </span>
                            <span className="grid min-w-0 gap-1 text-sm wrap-anywhere">
                              <strong className="font-medium">
                                {proposalTitle(action, cardName)}
                              </strong>
                              {action.description && <span>{action.description}</span>}
                              {action.reason && (
                                <span className="text-muted-foreground">{action.reason}</span>
                              )}
                              {action.write_scope.length > 0 && (
                                <span className="font-mono text-xs text-muted-foreground">
                                  {action.write_scope.join(" · ")}
                                </span>
                              )}
                              {!action.applicable && (
                                <span className="text-xs text-warning-foreground">
                                  {action.blocked_reason || "当前不可执行"}
                                </span>
                              )}
                            </span>
                          </label>
                        ))}
                      </div>
                    </fieldset>
                  ),
              )}
              {unsupported.length > 0 && (
                <ul className="divide-y divide-border rounded-lg border border-border px-3 text-sm">
                  {unsupported.map((action) => (
                    <li key={action.index} className="grid gap-1 py-3">
                      <span>{action.title || action.reason || "无法识别的变更"}</span>
                      <span className="text-muted-foreground">
                        {action.blocked_reason || "当前不可执行"}
                      </span>
                    </li>
                  ))}
                </ul>
              )}
            </section>
          )}
          {history.length > 0 && (
            <details className="space-y-2 border-t border-border pt-4">
              <summary className="cursor-pointer text-sm font-medium">
                历史梳理记录 ({history.length})
              </summary>
              {history.map((item, index) => (
                <details key={item.key} className="space-y-3 rounded-lg border border-border p-3">
                  <summary className="cursor-pointer text-sm text-muted-foreground">
                    第 {index + 1} 条 · {states[item.status] ?? item.status}
                  </summary>
                  <Report analysis={item} environmentId={environmentId} />
                </details>
              ))}
            </details>
          )}
        </DialogPanel>
        {actions.length > 0 && (
          <DialogFooter className="sm:items-center sm:justify-between">
            <div className="text-sm text-muted-foreground">
              <p aria-live="polite">
                已选 {selected.length} 项 · {applicable.length} 项可应用
              </p>
              <p>应用后仅更新看板，任务须另行启动。</p>
            </div>
            <Button
              disabled={!editable || selected.length === 0}
              onClick={() => void onApply(selected.map(({ index }) => index).sort((a, b) => a - b))}
            >
              {applying ? "正在应用…" : "应用所选规划"}
            </Button>
          </DialogFooter>
        )}
      </DialogPopup>
    </Dialog>
  );
}
