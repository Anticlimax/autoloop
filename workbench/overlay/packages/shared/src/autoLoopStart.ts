import type {
  ModelSelection,
  ProviderInstanceId,
  ProviderOptionDescriptor,
  ServerProvider,
} from "@t3tools/contracts";
import { getModelSelectionStringOptionValue, resolveSelectableModel } from "./model.ts";

type SelectDescriptor = Extract<ProviderOptionDescriptor, { type: "select" }>;

const legacyEffortIds = [
  "reasoningEffort",
  "effort",
  "reasoning",
  "variant",
  "reasoning_effort",
  "thinking_level",
  "thought_level",
];

export function workbenchEffortDescriptor(
  provider: ServerProvider | undefined,
  model: string,
): SelectDescriptor | undefined {
  if (!provider) return undefined;
  const slug = resolveSelectableModel(provider.driver, model, provider.models);
  const descriptors = provider.models.find((entry) => entry.slug === slug)?.capabilities
    ?.optionDescriptors;
  return descriptors?.find(
    (descriptor): descriptor is SelectDescriptor =>
      descriptor.type === "select" &&
      (descriptor.role === "reasoning" ||
        legacyEffortIds.includes(descriptor.id) ||
        descriptor.id === "thinking"),
  );
}

export function workbenchProfile(selection: ModelSelection, provider?: ServerProvider) {
  const descriptor = workbenchEffortDescriptor(provider, selection.model);
  const effort = descriptor
    ? getModelSelectionStringOptionValue(selection, descriptor.id)
    : legacyEffortIds
        .map((id) => getModelSelectionStringOptionValue(selection, id))
        .find((value) => value !== undefined);
  return {
    provider: selection.instanceId,
    model: selection.model,
    ...(effort ? { effort } : {}),
  };
}

export function workspaceStartAgent(selection: ModelSelection, provider?: ServerProvider) {
  const { effort } = workbenchProfile(selection, provider);
  return {
    agent: `workspace:${selection.instanceId}/${selection.model}`,
    ...(effort ? { effort } : {}),
  };
}

export function workspaceProfileSelection(
  profile: { provider: ProviderInstanceId; model: string; effort?: string },
  provider?: ServerProvider,
): ModelSelection {
  const descriptor = workbenchEffortDescriptor(provider, profile.model);
  const id =
    descriptor?.id ??
    ((provider?.driver ?? profile.provider) === "codex" ? "reasoningEffort" : "effort");
  return {
    instanceId: profile.provider,
    model: profile.model,
    ...(profile.effort ? { options: [{ id, value: profile.effort }] } : {}),
  };
}
