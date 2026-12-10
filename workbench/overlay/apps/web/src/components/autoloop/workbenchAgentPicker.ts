import type {
  EnvironmentId,
  ModelSelection,
  ProjectId,
  ProviderInstanceId,
} from "@t3tools/contracts";
import { workbenchProfile } from "@t3tools/shared/autoLoopStart";
import { resolveSelectableModel } from "@t3tools/shared/model";
import { exhaustedUsageWindow } from "@t3tools/shared/usageLimits";
import type { AppModelOption } from "../../modelSelection";
import { isProviderInstancePickerReady, type ProviderInstanceEntry } from "../../providerInstances";

export function workbenchInitialSelection(
  project: { id: ProjectId; environmentId: EnvironmentId } | undefined,
  source: { projectId: ProjectId; environmentId: EnvironmentId; selection: ModelSelection } | null,
  projectDefault: ModelSelection | null,
): ModelSelection | null {
  return project &&
    source?.projectId === project.id &&
    source.environmentId === project.environmentId
    ? source.selection
    : projectDefault;
}

export function workbenchRoutingCandidates(
  entries: readonly ProviderInstanceEntry[],
  models: ReadonlyMap<ProviderInstanceId, readonly AppModelOption[]>,
  preferences: readonly (ModelSelection | null)[],
  now: number,
) {
  const candidates = new Map<string, ReturnType<typeof workbenchProfile>>();
  const usable = new Map(
    entries.filter(isProviderInstancePickerReady).map((entry) => [entry.instanceId, entry]),
  );
  function add(selection: ModelSelection) {
    const entry = usable.get(selection.instanceId);
    const options = models.get(selection.instanceId);
    if (!entry || !options) return;
    const slug = resolveSelectableModel(entry.driverKind, selection.model, options);
    const model = options.find((option) => option.slug === slug);
    if (!model || model.isUnavailable || exhaustedUsageWindow(entry.snapshot, now, model.slug))
      return;
    if (
      model.subProvider &&
      entry.snapshot.subProviders?.some(
        (sub) => sub.name === model.subProvider && sub.unavailableReason !== undefined,
      )
    )
      return;
    const key = JSON.stringify([selection.instanceId, model.slug]);
    if (!candidates.has(key)) {
      candidates.set(key, workbenchProfile({ ...selection, model: model.slug }, entry.snapshot));
    }
  }
  for (const selection of preferences) if (selection) add(selection);
  for (const [instanceId, options] of models) {
    for (const option of options) add({ instanceId, model: option.slug });
  }
  return [...candidates.values()];
}
