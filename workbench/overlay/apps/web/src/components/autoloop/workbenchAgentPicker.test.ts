import { describe, expect, it } from "vite-plus/test";
import {
  EnvironmentId,
  ProjectId,
  ProviderInstanceId,
  ProviderDriverKind,
  type ModelSelection,
  type ServerProvider,
} from "@t3tools/contracts";
import { workspaceProfileSelection, workspaceStartAgent } from "@t3tools/shared/autoLoopStart";
import type { AppModelOption } from "../../modelSelection";
import { deriveProviderInstanceEntries } from "../../providerInstances";
import { workbenchInitialSelection, workbenchRoutingCandidates } from "./workbenchAgentPicker";

const host = EnvironmentId.make("host");
const app = ProjectId.make("app");
const codex = ProviderInstanceId.make("codex-work");
const claude = ProviderInstanceId.make("claude");
const unavailable = ProviderInstanceId.make("offline");
const pick: ModelSelection = {
  instanceId: codex,
  model: "gpt-test",
  options: [{ id: "reasoningEffort", value: "high" }],
};
const defaultPick: ModelSelection = { instanceId: claude, model: "claude-test" };
const source = { projectId: app, environmentId: host, selection: pick };

const option = (slug: string): AppModelOption => ({ slug, name: slug, isCustom: false });
const snapshot = (
  instanceId: ProviderInstanceId,
  driver: string,
  models: ServerProvider["models"],
  enabled = true,
): ServerProvider => ({
  instanceId,
  driver: ProviderDriverKind.make(driver),
  enabled,
  models,
  installed: true,
  version: null,
  slashCommands: [],
  skills: [],
  status: "ready",
  auth: { status: "authenticated" },
  checkedAt: "2026-12-06T06:00:00Z",
});
const codexSnapshot = snapshot(codex, "codex", [
  {
    ...option("gpt-test"),
    capabilities: {
      optionDescriptors: [
        {
          id: "reasoningEffort",
          type: "select",
          label: "Effort",
          options: [{ id: "high", label: "High" }],
        },
      ],
    },
  },
]);

describe("workbench Agent picker", () => {
  it("inherits instance, model and effort only from the matching host and project", () => {
    expect(
      workbenchInitialSelection({ id: app, environmentId: host }, source, defaultPick),
    ).toEqual(pick);
    expect(
      workbenchInitialSelection(
        { id: app, environmentId: EnvironmentId.make("other") },
        source,
        defaultPick,
      ),
    ).toEqual(defaultPick);
    expect(
      workbenchInitialSelection(
        { id: ProjectId.make("other"), environmentId: host },
        source,
        defaultPick,
      ),
    ).toEqual(defaultPick);
    expect(workbenchInitialSelection({ id: app, environmentId: host }, null, defaultPick)).toEqual(
      defaultPick,
    );
  });

  it("constructs the manual request and restores effort for a custom provider instance", () => {
    expect(workspaceStartAgent(pick, codexSnapshot)).toEqual({
      agent: "workspace:codex-work/gpt-test",
      effort: "high",
    });
    expect(workspaceStartAgent(defaultPick)).toEqual({ agent: "workspace:claude/claude-test" });
    expect(
      workspaceProfileSelection(
        { provider: codex, model: "gpt-test", effort: "high" },
        codexSnapshot,
      ),
    ).toEqual(pick);
  });

  it("ranks available catalog candidates by preferences and excludes missing or disabled choices", () => {
    const entries = deriveProviderInstanceEntries([
      snapshot(claude, "claudeAgent", []),
      codexSnapshot,
      snapshot(unavailable, "codex", [], false),
    ]);
    const models = new Map([
      [claude, [option("claude-test"), option("other")]],
      [codex, [option("gpt-test"), { ...option("gone"), isUnavailable: true }]],
      [unavailable, [option("offline")]],
    ]);
    expect(
      workbenchRoutingCandidates(
        entries,
        models,
        [
          pick,
          defaultPick,
          { instanceId: codex, model: "gone" },
          { instanceId: unavailable, model: "offline" },
          { instanceId: codex, model: "missing" },
        ],
        0,
      ),
    ).toEqual([
      { provider: codex, model: "gpt-test", effort: "high" },
      { provider: claude, model: "claude-test" },
      { provider: claude, model: "other" },
    ]);
  });
});
