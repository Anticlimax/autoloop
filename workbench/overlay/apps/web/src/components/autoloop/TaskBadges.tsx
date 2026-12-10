import { Flag } from "lucide-react";
import { columns, count, type ColumnKey } from "./model";
import { Dot } from "./ui";

export function BoardColumnHeading({
  column,
  label = columns[column].label,
  total,
}: {
  column: ColumnKey;
  label?: string;
  total: number;
}) {
  return (
    <h2 className="column-heading">
      <Dot tone={columns[column].tone} />
      <span>{label}</span>
      <small>{count(total)}</small>
    </h2>
  );
}

export function TaskStatus({ label, column }: { label: string; column?: ColumnKey | undefined }) {
  const tone = column ? columns[column].tone : "neutral";
  return (
    <span className={`task-badge ${tone}`}>
      <Dot tone={tone} />
      {label}
    </span>
  );
}

export function TaskPriority({ label }: { label: string }) {
  const tone =
    label === "紧急" ? "urgent" : label === "高" ? "high" : label === "低" ? "low" : "normal";
  return (
    <span className="task-priority" data-tone={tone} aria-label={`优先级：${label}`}>
      <Flag size={12} strokeWidth={1.8} aria-hidden="true" />
      {label}
    </span>
  );
}

export const workflowStateLabels: Record<string, string> = {
  Inbox: "待整理",
  Backlog: "待排期",
  Todo: "待安排",
  Ready: "可以开始",
  InProgress: "进行中",
  InReview: "待复验",
  Blocked: "遇到阻碍",
  WaitingHuman: "待人工确认",
  Merging: "正在合并",
  Done: "已完成",
  Cancelled: "已归档",
};
