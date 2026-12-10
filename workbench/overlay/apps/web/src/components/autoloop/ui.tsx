import { Select, SelectItem, SelectPopup, SelectTrigger, SelectValue } from "../ui/select";
import { useEffect, useState, type ReactNode } from "react";
import { Inbox as InboxIcon } from "lucide-react";
import { businessText, type Project } from "./model";

export function Dot({ tone = "neutral" }: { tone?: string | undefined }) {
  return <span className={`dot ${tone}`} aria-hidden="true" />;
}

export function Empty({ heading, children }: { heading: string; children?: ReactNode }) {
  return (
    <section className="empty">
      <span className="empty-icon">
        <InboxIcon size={40} strokeWidth={1.25} />
      </span>
      <h2>{heading}</h2>
      {children}
    </section>
  );
}

export function useSkeletonDelay() {
  const [shown, setShown] = useState(false);
  useEffect(() => {
    const timer = window.setTimeout(() => setShown(true), 120);
    return () => window.clearTimeout(timer);
  }, []);
  return shown;
}

export function Skeleton({ count = 3, kind = "decision" }: { count?: number; kind?: string }) {
  const shown = useSkeletonDelay();
  return (
    <div className={`skeleton-list ${kind}`} aria-label="正在加载" role="status" aria-busy="true">
      {shown &&
        Array.from({ length: count }, (_, index) => (
          <div key={index} className="skeleton-card" aria-hidden="true">
            <i />
            <i />
            <i />
            <i />
            <div>
              <i />
              <i />
            </div>
            <i />
          </div>
        ))}
    </div>
  );
}

export function SelectMenu<Value extends string>({
  label,
  value,
  options,
  onChange,
  disabled,
}: {
  label: string;
  value: Value;
  options: { value: Value; label: string }[];
  onChange: (value: Value) => void;
  disabled?: boolean;
}) {
  return (
    <Select
      items={options}
      value={value}
      onValueChange={(next) => {
        if (next !== null) onChange(next);
      }}
      disabled={disabled}
    >
      <SelectTrigger size="sm" aria-label={label}>
        <SelectValue />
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

export function Filters({
  projects,
  value,
  set,
  label = "筛选项目",
}: {
  projects: Pick<Project, "slug" | "name">[];
  value: string;
  set: (value: string) => void;
  label?: string;
}) {
  return (
    <div className="filters" role="group" aria-label={label}>
      <button className="pill" aria-pressed={!value} onClick={() => set("")}>
        全部项目
      </button>
      {projects.map((project) => (
        <button
          key={project.slug}
          className="pill"
          aria-pressed={value === project.slug}
          onClick={() => set(project.slug)}
        >
          {businessText(project.name, "项目")}
        </button>
      ))}
    </div>
  );
}
