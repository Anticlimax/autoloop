import type { ReactNode } from "react";
import type { GraphEdge, GraphNode } from "./model";

export type SequenceLevel = { keys: string[]; unresolved: boolean };
export function layerLabel(
  level: SequenceLevel,
  index: number,
  independent: boolean,
  hasCrossGroupParents: boolean,
) {
  if (level.unresolved) return "顺序待核对";
  if (hasCrossGroupParents && index === 0) return independent ? "组内无前置" : "组内起点";
  if (independent) return "未登记执行依赖";
  return index === 0 ? "起点" : "第 " + (index + 1) + " 层";
}
interface Props {
  renderFlow?: ((levels: SequenceLevel[], independent: boolean) => ReactNode) | undefined;
  keys: string[];
  links: GraphEdge[];
  crossGroupParents: ReadonlyMap<string, ReadonlySet<string>>;
  nodes: Record<string, GraphNode>;
  title: (key: string) => string;
  number: (key: string) => string;
  status: (key: string) => string;
  selected: string;
  select: (key: string) => void;
}

export function TaskSequence({
  renderFlow,
  keys,
  links,
  crossGroupParents,
  nodes,
  title,
  number,
  status,
  selected,
  select,
}: Props) {
  const parents = new Map(keys.map((id) => [id, new Set<string>()]));
  const children = new Map(keys.map((id) => [id, new Set<string>()]));
  const prerequisites = new Map(keys.map((id) => [id, { satisfied: 0, total: 0, known: 0 }]));
  for (const { from, to, kind, decision } of links) {
    if (kind !== "hard_blocks" && kind !== "contract_then_parallel") continue;
    const count = prerequisites.get(to);
    if (count) {
      count.total++;
      if (decision) count.known++;
      if (decision === "satisfied") count.satisfied++;
    }
    if (!parents.has(to) || !children.has(from)) continue;
    parents.get(to)!.add(from);
    children.get(from)!.add(to);
  }
  const sorted = [...keys].sort(
    (a, b) => number(a).localeCompare(number(b), "zh", { numeric: true }) || a.localeCompare(b),
  );
  if (!sorted.length) return <p className="sequence-empty">没有符合筛选条件的任务。</p>;
  const done = new Set<string>();
  const levels: SequenceLevel[] = [];
  const remaining = sorted;
  while (done.size < remaining.length) {
    const layer = remaining.filter(
      (k) => !done.has(k) && [...parents.get(k)!].every((p) => done.has(p)),
    );
    if (!layer.length) {
      levels.push({ keys: remaining.filter((k) => !done.has(k)), unresolved: true });
      break;
    }
    levels.push({ keys: layer, unresolved: false });
    for (const k of layer) done.add(k);
  }
  // A transitive edge remains available in the inspector. Only the immediate
  // branches count towards a visible join or fork.
  const ancestors = new Map<string, Set<string>>();
  for (const level of levels)
    for (const k of level.keys) {
      const all = new Set(parents.get(k));
      for (const p of parents.get(k)!)
        for (const ancestor of ancestors.get(p) ?? []) all.add(ancestor);
      ancestors.set(k, all);
    }
  const immediate = (k: string) =>
    [...parents.get(k)!].filter(
      (p) => ![...parents.get(k)!].some((q) => q !== p && ancestors.get(q)?.has(p)),
    );
  const independent = sorted.every((key) => parents.get(key)!.size === 0);
  const hasHiddenParents =
    independent && [...prerequisites.values()].some(({ total }) => total > 0);
  return (
    <div className={renderFlow ? "task-sequence sequence-flow" : "task-sequence"}>
      {renderFlow
        ? renderFlow(levels, independent)
        : levels.map((level, i) => (
            <section key={level.keys[0]} className="sequence-level">
              <h3>
                <span>
                  {hasHiddenParents
                    ? "当前视图内无可见前置"
                    : layerLabel(level, i, independent, crossGroupParents.size > 0)}
                </span>
                {!independent && !level.unresolved && level.keys.length > 1 && (
                  <small>
                    {level.keys.length} 项同层 · 已完成{" "}
                    {level.keys.filter((k) => nodes[k]?.state === "Done").length} 项
                  </small>
                )}
              </h3>
              <div className="sequence-cards">
                {level.keys.map((k) => {
                  const before = immediate(k);
                  const after = [...children.get(k)!].filter((c) => immediate(c).includes(k));
                  const outside = crossGroupParents.get(k);
                  const optional = nodes[k]?.optional;
                  const count = prerequisites.get(k)!;
                  return (
                    <button
                      type="button"
                      className="sequence-card"
                      key={k}
                      data-neighbor={before.includes(selected) || after.includes(selected)}
                      data-join={before.length > 1}
                      aria-pressed={selected === k}
                      onClick={() => select(k)}
                    >
                      <span>
                        <b>{number(k)}</b> {status(k)} {optional ? "· 可选" : ""}
                      </span>
                      <strong>{title(k)}</strong>
                      {independent && !outside && count.total === 0 && (
                        <small>
                          {links.some((e) => e.from === k || e.to === k)
                            ? "有其他关联 · 未登记阻塞"
                            : "未登记连线"}
                        </small>
                      )}
                      {before.length > 0 && (
                        <small>
                          {before.length > 1 ? "合流 · 来自 " : "接续 "}
                          {before.map(number).join("、")}
                        </small>
                      )}
                      {count.known > 0 && (
                        <small>
                          前置 {count.satisfied}/{count.total} 已满足
                        </small>
                      )}
                      {outside && <small>组外前置 · {[...outside].map(number).join("、")}</small>}
                      {after.length > 1 && <small>分支 → {after.map(number).join("、")}</small>}
                      {!independent && !after.length && !level.unresolved && (
                        <small>本链终点</small>
                      )}
                    </button>
                  );
                })}
              </div>
            </section>
          ))}
    </div>
  );
}
