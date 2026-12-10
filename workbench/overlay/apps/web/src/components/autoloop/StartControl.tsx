import { useEffect, useState } from "react";
import {
  ChevronDown,
  ListChecks,
  Pause,
  Play,
  SlidersHorizontal,
  Square,
  Waypoints,
} from "lucide-react";
import type { ModelSelection } from "@t3tools/contracts";
import {
  workbenchEffortDescriptor,
  workbenchProfile,
  workspaceStartAgent,
} from "@t3tools/shared/autoLoopStart";
import { resolveSelectableModel } from "@t3tools/shared/model";
import { resolveProjectSettings } from "@t3tools/shared/projectSettings";
import { resolveNewThreadModelSelection } from "@t3tools/shared/usageLimits";
import { useComposerDraftStore } from "../../composerDraftStore";
import { useEnvironmentSettings } from "../../hooks/useSettings";
import { draftModelSelectionApplies, threadHasStarted } from "../../lib/chatThreadActions";
import { getAppModelOptionsForInstance } from "../../modelSelection";
import {
  NO_PROVIDER_MODEL_SELECTION,
  isProviderInstancePickerReady,
  providerInstanceEntriesFor,
  resolveProjectDefaultProviderModelSelection,
} from "../../providerInstances";
import { useProjects, useThreadShell } from "../../state/entities";
import { useEnvironmentProviders } from "../../state/environments";
import { ComposerEffortColumn } from "../chat/ComposerModelEffort";
import { ProviderModelPicker } from "../chat/ProviderModelPicker";
import type { TraitsSelectionInput } from "../chat/TraitsPicker";
import { Button } from "../ui/button";
import { Collapsible, CollapsiblePanel, CollapsibleTrigger } from "../ui/collapsible";
import {
  Dialog,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogPopup,
  DialogTitle,
  DialogTrigger,
} from "../ui/dialog";
import { closeOpenPopups } from "../ui/open-popups";
import { Select, SelectItem, SelectPopup, SelectTrigger, SelectValue } from "../ui/select";
import { useAutoLoop } from "./api";
import type { RegisteredProject } from "./ProjectManagement";
import { newRequestId } from "./requestId";
import { autoLoopJson } from "./transport";
import { workbenchInitialSelection, workbenchRoutingCandidates } from "./workbenchAgentPicker";

type Agent = { provider: string; model: string; effort: string };
type AgentCatalog = { agents: Record<string, Agent>; workspace_sessions?: boolean };
type TaskRef = { task_key: string; task_number: string | null; title: string };
type PickupPreview = {
  cards: (TaskRef & { prerequisite_issue: string | null })[];
  skipped_external: (TaskRef & { issue: string })[];
  planning_pool_count: number;
};
type Preflight = {
  paused: boolean;
  pause_mode?: "soft" | "emergency" | null;
  baseline?: string | null;
  baseline_behind_default?: number;
  baseline_issue?: string | null;
  pickup_preview?: PickupPreview;
  cards: (TaskRef & {
    issue: string | null;
    status: string;
    registered_regression?: boolean;
  })[];
};
type Receipt = {
  auto_pickup?: boolean;
  cards: {
    task_key: string;
    task_number: string | null;
    status: "queued" | "unavailable" | "previously_processed";
    agent: Agent | null;
    selection_reason?: string;
    issue?: string;
  }[];
};
type QueueAction = "pause" | "resume" | "stop";
type QueueReceipt = Pick<Preflight, "paused" | "pause_mode"> & {
  stopping?: number;
  stop_unconfirmed?: string[];
};
type StartProps = { slug: string; task?: string; retry?: boolean; onChange: () => void };

function agentLabel(agent: Agent) {
  return [agent.provider, agent.model, agent.effort].filter(Boolean).join(" · ");
}

export function StartControl(props: StartProps) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [receipt, setReceipt] = useState<{ message: string; routes: Receipt["cards"] }>();
  const label = props.task ? (props.retry ? "重新执行任务" : "启动此任务") : "激活自动接单";
  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (busy) return;
        if (next) {
          closeOpenPopups();
          setReceipt(undefined);
        }
        setOpen(next);
      }}
    >
      <DialogTrigger render={<Button variant="outline" size="sm" />}>
        <Play aria-hidden="true" /> {label}
      </DialogTrigger>
      {receipt && (
        <div className="start-receipt">
          <p role="status">{receipt.message}</p>
          {receipt.routes.length > 0 && (
            <Collapsible>
              <CollapsibleTrigger className="text-button">
                查看路由回执 <ChevronDown size={14} aria-hidden="true" />
              </CollapsibleTrigger>
              <CollapsiblePanel animate={false}>
                <ul>
                  {receipt.routes.map((route) => (
                    <li key={route.task_key}>
                      <strong>{route.task_number ?? "任务"}</strong>
                      {route.agent && <> · {agentLabel(route.agent)}</>}
                      {route.selection_reason && <p>{route.selection_reason}</p>}
                      {route.issue && <p>{route.issue}</p>}
                    </li>
                  ))}
                </ul>
              </CollapsiblePanel>
            </Collapsible>
          )}
        </div>
      )}
      <DialogPopup data-autoloop-start-dialog="" showCloseButton={false}>
        {open && (
          <StartDialog
            {...props}
            label={label}
            busy={busy}
            setBusy={setBusy}
            cancel={() => setOpen(false)}
            queued={(message, routes) => {
              setReceipt({ message, routes });
              setOpen(false);
              props.onChange();
            }}
          />
        )}
      </DialogPopup>
    </Dialog>
  );
}

function StartDialog({
  slug,
  task,
  onChange,
  label,
  busy,
  setBusy,
  cancel,
  queued,
}: StartProps & {
  label: string;
  busy: boolean;
  setBusy: (busy: boolean) => void;
  cancel: () => void;
  queued: (message: string, routes: Receipt["cards"]) => void;
}) {
  const { fetch, environmentId, sourceThreadId } = useAutoLoop();
  const settings = useEnvironmentSettings(environmentId);
  const providers = useEnvironmentProviders().get(environmentId) ?? [];
  const projects = useProjects();
  const sourceRef = sourceThreadId ? { environmentId, threadId: sourceThreadId } : null;
  const source = useThreadShell(sourceRef);
  const sourceSelection = useComposerDraftStore((state) => {
    if (!sourceRef) return null;
    const draft = state.getComposerDraft(sourceRef);
    return draft?.activeProvider && draftModelSelectionApplies(draft, threadHasStarted(source))
      ? (draft.modelSelectionByProvider[draft.activeProvider] ?? null)
      : null;
  });

  const [catalog, setCatalog] = useState<AgentCatalog>();
  const [repoPath, setRepoPath] = useState<string>();
  const [selected, setSelected] = useState<ModelSelection>();
  const [legacyAgent, setLegacyAgent] = useState<string>();
  const [automatic, setAutomatic] = useState(false);
  const [key, setKey] = useState("");
  const [error, setError] = useState("");
  const [preflight, setPreflight] = useState<Preflight>();
  const [refresh, setRefresh] = useState(0);
  const [confirmStop, setConfirmStop] = useState(false);
  const [queueNotice, setQueueNotice] = useState("");
  const endpoint = "/projects/" + encodeURIComponent(slug);

  useEffect(() => {
    const controller = new AbortController();
    autoLoopJson<Preflight>(fetch, endpoint + "/preflight", undefined, controller.signal)
      .then((value) => {
        if (!controller.signal.aborted) setPreflight(value);
      })
      .catch(() => {
        if (!controller.signal.aborted) setError("无法读取启动预检，请重新打开。");
      });
    return () => controller.abort();
  }, [fetch, endpoint, refresh]);

  useEffect(() => {
    const controller = new AbortController();
    const loadCatalog = async () => {
      const agents = await autoLoopJson<AgentCatalog>(
        fetch,
        "/agents",
        undefined,
        controller.signal,
      );
      const registered = agents.workspace_sessions
        ? await autoLoopJson<{ projects: RegisteredProject[] }>(
            fetch,
            "/projects",
            undefined,
            controller.signal,
          )
        : null;
      if (controller.signal.aborted) return;
      setRepoPath(registered?.projects.find((item) => item.slug === slug)?.repo_path);
      setCatalog(agents);
    };
    void loadCatalog().catch(() => {
      if (!controller.signal.aborted) setError("无法读取项目执行配置，请重新打开。");
    });
    return () => controller.abort();
  }, [fetch, slug]);

  const project = projects.find(
    (item) => item.environmentId === environmentId && item.workspaceRoot === repoPath,
  );
  const projectSettings = project
    ? resolveProjectSettings(settings, project.id, project).settings
    : null;
  const [now] = useState(Date.now);
  const configuredDefault =
    projectSettings?.defaultModelSelection ??
    (project ? resolveProjectDefaultProviderModelSelection(providers, settings, project.id) : null);
  const fallback = projectSettings?.fallbackModelSelection ?? null;
  const projectDefault = resolveNewThreadModelSelection({
    defaultSelection: configuredDefault,
    fallbackSelection: fallback,
    providers,
    settings,
    projectId: project?.id ?? null,
    now,
  }).selection;
  const initial = workbenchInitialSelection(
    project,
    source
      ? {
          projectId: source.projectId,
          environmentId: source.environmentId,
          selection: sourceSelection ?? source.modelSelection,
        }
      : null,
    projectDefault,
  );
  const selection = selected ?? initial;
  const entries = providerInstanceEntriesFor(providers, settings, project?.id ?? null);
  const models = new Map(
    entries.map((entry) => [
      entry.instanceId,
      getAppModelOptionsForInstance(
        settings,
        entry,
        selection?.instanceId === entry.instanceId ? selection.model : null,
      ),
    ]),
  );
  const active = entries.find((entry) => entry.instanceId === selection?.instanceId);
  const selectedModels = active ? (models.get(active.instanceId) ?? []) : [];
  const selectedSlug =
    active && resolveSelectableModel(active.driverKind, selection?.model, selectedModels);
  const selectedModel = selectedModels.find((model) => model.slug === selectedSlug);
  const effort = selection ? workbenchProfile(selection, active?.snapshot).effort : undefined;
  const descriptor = selection && workbenchEffortDescriptor(active?.snapshot, selection.model);
  const candidates =
    automatic && project
      ? workbenchRoutingCandidates(entries, models, [selection, configuredDefault, fallback], now)
      : [];

  const card = preflight?.cards.find((item) => item.task_key === task);
  const canEmergencyStop = preflight?.pause_mode !== undefined;
  const taskPreflight =
    card?.issue ??
    (card?.status === "ready"
      ? "可立即运行"
      : card?.status === "prepare"
        ? "启动后自动补齐计划"
        : "当前没有这张卡的预检结果");
  const preview = preflight?.pickup_preview;
  const baselineLag = preflight?.baseline_behind_default ?? 0;
  const baselineIssue =
    preflight?.baseline_issue ||
    (baselineLag > 0 ? `集成分支落后于主分支 ${baselineLag} 个提交，请先对齐基线。` : "");
  const projectStartBlocked = !task && (!preview || !!baselineIssue);
  const waiting =
    !task && preflight && preview
      ? preflight.cards.filter((item) => item.status === "waiting" && item.issue !== baselineIssue)
      : [];
  const regression = card?.registered_regression === true;
  const legacyAgents = Object.entries(catalog?.agents ?? {});
  const legacy = legacyAgent ?? legacyAgents[0]?.[0];
  const routingAvailable = catalog?.workspace_sessions ? candidates.length > 0 : !!legacy;
  const execution = regression
    ? { agent: "local-checks" }
    : catalog?.workspace_sessions
      ? automatic
        ? candidates.length
          ? { agent: "auto", candidates }
          : null
        : project &&
            selection &&
            active &&
            isProviderInstancePickerReady(active) &&
            selectedModel &&
            !selectedModel.isUnavailable &&
            !active.snapshot.subProviders?.some(
              (sub) =>
                sub.name === selectedModel.subProvider && sub.unavailableReason !== undefined,
            )
          ? workspaceStartAgent(selection, active.snapshot)
          : null
      : legacy
        ? { agent: automatic ? "auto" : legacy }
        : null;

  function choose(selection: ModelSelection) {
    setSelected(selection);
    setKey("");
  }

  function chooseMode(next: boolean) {
    if (next === automatic) return;
    setAutomatic(next);
    setKey("");
  }

  const traits: TraitsSelectionInput | null =
    selection && active && descriptor
      ? {
          provider: active.driverKind,
          instanceId: active.instanceId,
          model: selection.model,
          models: active.models.map((model) => ({
            ...model,
            capabilities: {
              ...model.capabilities,
              optionDescriptors: model.slug === selectedSlug ? [descriptor] : [],
            },
          })),
          modelOptions: selection.options,
          allowPromptInjectedEffort: false,
          onModelOptionsChange: (options) =>
            choose({
              instanceId: selection.instanceId,
              model: selection.model,
              ...(options ? { options } : {}),
            }),
        }
      : null;

  async function controlQueue(action: QueueAction) {
    if (!preflight || busy) return;
    setBusy(true);
    setError("");
    setQueueNotice("");
    try {
      const receipt = await autoLoopJson<QueueReceipt>(fetch, endpoint + "/queue", { action });
      const unconfirmed = receipt.stop_unconfirmed?.length ?? 0;
      setQueueNotice(
        action === "stop"
          ? `项目已暂停领单，${receipt.stopping ?? 0} 项已请求停止${unconfirmed ? `，${unconfirmed} 项尚未确认停止` : ""}。`
          : receipt.paused
            ? "项目领单已暂停。"
            : "项目领单已恢复。",
      );
      setConfirmStop(false);
      setPreflight(undefined);
      setRefresh((value) => value + 1);
      onChange();
    } catch (error) {
      setError(error instanceof Error ? error.message : "处理失败，请重试。");
    } finally {
      setBusy(false);
    }
  }

  async function start() {
    if (!preflight || preflight.paused || projectStartBlocked || !execution || busy || confirmStop)
      return;
    const requestKey = key || newRequestId();
    setKey(requestKey);
    setBusy(true);
    setError("");
    try {
      const receipt = await autoLoopJson<Receipt>(fetch, endpoint + "/start", {
        ...execution,
        key: requestKey,
        ...(task ? { task } : {}),
      });
      if (!task && receipt.auto_pickup === true) {
        queued("已激活自动接单，调度器会从待发车跑道领取符合条件的任务。", []);
        return;
      }
      const queuedCards = receipt.cards.filter((card) => card.status === "queued");
      const unavailable = receipt.cards.filter((card) => card.status === "unavailable");
      const count = queuedCards.length;
      const route = queuedCards[0];
      const selectionReceipt =
        automatic && task && route?.agent
          ? ` ${agentLabel(route.agent)}。${route.selection_reason ?? ""}`
          : "";
      queued(
        count === 0
          ? (unavailable[0]?.issue ?? "当前没有可加入执行队列的卡片。")
          : task
            ? `${route?.task_number ?? "任务"} 已加入执行队列。${selectionReceipt}`
            : `已加入 ${count} 张卡片，Agent 将按优先级和依赖选单。${unavailable.length ? ` ${unavailable.length} 张暂不可运行。` : ""}`,
        automatic && !task ? [...queuedCards, ...unavailable] : [],
      );
    } catch (error) {
      setError(error instanceof Error ? error.message : "启动请求失败，请重试。");
    } finally {
      setBusy(false);
    }
  }

  return (
    <form
      onSubmit={(event) => {
        event.preventDefault();
        void start();
      }}
    >
      <DialogHeader>
        <DialogTitle>{label}</DialogTitle>
        <DialogDescription>
          {task ? "只为当前任务提交启动请求。" : "确认后，项目会持续从待发车跑道接单。"}
        </DialogDescription>
      </DialogHeader>
      <div className="autoloop-start-body">
        {!task && (
          <section className="autoloop-start-preflight" aria-label="发车预览">
            <h3>
              <ListChecks size={16} aria-hidden="true" /> 发车预览
            </h3>
            {baselineIssue && (
              <div role="alert" className="text-destructive">
                {baselineIssue}
              </div>
            )}
            {!baselineIssue && preflight?.baseline && preflight.baseline_behind_default === 0 && (
              <p>集成分支已对齐主分支。</p>
            )}
            {preview ? (
              <>
                <dl>
                  <div>
                    <dt>本批待发车</dt>
                    <dd>{preview.cards.length}</dd>
                  </div>
                  <div>
                    <dt>跳过外部阻塞</dt>
                    <dd>{preview.skipped_external.length}</dd>
                  </div>
                  <div>
                    <dt>跳过规划池</dt>
                    <dd>{preview.planning_pool_count}</dd>
                  </div>
                </dl>
                {preview.cards.length ? (
                  <ol aria-label="本批发车顺序">
                    {preview.cards.map((item) => (
                      <li key={item.task_key}>
                        {item.task_number && <strong>{item.task_number} · </strong>}
                        {item.title}
                        {item.prerequisite_issue && <p>{item.prerequisite_issue}</p>}
                      </li>
                    ))}
                  </ol>
                ) : (
                  <p role="status">本批暂无可发车任务。</p>
                )}
                {waiting.length > 0 && (
                  <Collapsible>
                    <CollapsibleTrigger data-autoloop-start-disclosure="">
                      查看等待原因 <ChevronDown size={14} aria-hidden="true" />
                    </CollapsibleTrigger>
                    <CollapsiblePanel animate={false}>
                      <ul className="max-h-28 overflow-auto">
                        {waiting.map((item) => (
                          <li key={item.task_key}>
                            {item.task_number ?? item.title} · {item.issue}
                          </li>
                        ))}
                      </ul>
                    </CollapsiblePanel>
                  </Collapsible>
                )}
              </>
            ) : (
              <p role="status">
                {preflight ? "当前引擎未返回发车预览。" : error ? "暂无预检结果" : "正在读取预检…"}
              </p>
            )}
          </section>
        )}
        {regression ? (
          <p>运行项目登记的回归测试</p>
        ) : catalog?.workspace_sessions && !project ? (
          <p role="status">当前主机未找到匹配的 T3 项目。</p>
        ) : catalog ? (
          <section className="autoloop-start-routing">
            <fieldset className="autoloop-start-modes" disabled={busy}>
              <legend className="sr-only">模型选择方式</legend>
              <label>
                <input
                  type="radio"
                  className="sr-only"
                  name="routing-mode"
                  checked={!automatic}
                  onChange={() => chooseMode(false)}
                />
                <SlidersHorizontal size={16} aria-hidden="true" />
                指定模型
              </label>
              <label>
                <input
                  type="radio"
                  className="sr-only"
                  name="routing-mode"
                  checked={automatic}
                  onChange={() => chooseMode(true)}
                />
                <Waypoints size={16} aria-hidden="true" />
                按任务自动路由
              </label>
            </fieldset>
            <div className="autoloop-start-model">
              {automatic ? (
                <>
                  <strong>
                    {routingAvailable
                      ? catalog.workspace_sessions
                        ? `${candidates.length} 个可用候选`
                        : "使用引擎配置的候选模型"
                      : "没有可用于自动路由的模型"}
                  </strong>
                  {routingAvailable && (
                    <p>
                      按任务所需能力、同类任务通过记录和项目偏好选择。入队回执显示模型和选中理由。
                    </p>
                  )}
                </>
              ) : catalog.workspace_sessions ? (
                <>
                  <ProviderModelPicker
                    environmentId={environmentId}
                    refreshCatalogOnOpen={false}
                    activeInstanceId={
                      selection?.instanceId ?? NO_PROVIDER_MODEL_SELECTION.instanceId
                    }
                    model={selection?.model ?? ""}
                    lockedProvider={null}
                    instanceEntries={entries}
                    modelOptionsByInstance={models}
                    disabled={busy}
                    triggerAriaLabel="选择执行模型"
                    onInstanceModelChange={(instanceId, model) =>
                      choose(
                        selection?.instanceId === instanceId && selection.model === model
                          ? selection
                          : { instanceId, model },
                      )
                    }
                    effortColumn={<ComposerEffortColumn traits={traits} />}
                  />
                  <p role="status">
                    {selection
                      ? [
                          active?.displayName ?? selection.instanceId,
                          selectedModel?.name ?? selection.model,
                          effort,
                          execution ? "" : "暂不可用",
                        ]
                          .filter(Boolean)
                          .join(" · ")
                      : "请选择执行 Agent 和模型"}
                  </p>
                </>
              ) : legacy ? (
                <Select
                  value={legacy}
                  disabled={busy}
                  onValueChange={(value) => {
                    if (value) setLegacyAgent(value);
                    setKey("");
                  }}
                >
                  <SelectTrigger aria-label="执行 Agent">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectPopup>
                    {legacyAgents.map(([id, agent]) => (
                      <SelectItem key={id} value={id}>
                        {agentLabel(agent)}
                      </SelectItem>
                    ))}
                  </SelectPopup>
                </Select>
              ) : (
                <p role="status">暂无已配置的 Agent</p>
              )}
            </div>
          </section>
        ) : (
          !error && <p role="status">正在读取启动配置…</p>
        )}
        {task && (
          <section className="autoloop-start-preflight" aria-label="启动预检">
            <h3>
              <ListChecks size={16} aria-hidden="true" /> 启动预检
            </h3>
            <p role="status">
              {preflight ? taskPreflight : error ? "暂无预检结果" : "正在读取预检…"}
            </p>
          </section>
        )}
        {preflight && (
          <section className="autoloop-start-queue" aria-label="项目调度">
            <h3>
              项目调度
              {preflight.paused && (
                <span role="status">
                  {preflight.pause_mode === "emergency" ? "急停后已暂停领单" : "已暂停领单"}
                </span>
              )}
            </h3>
            {confirmStop ? (
              <div className="autoloop-start-confirm">
                <p>确认对整个项目急停？项目将停止领新任务，并向进行中的任务发送停止请求。</p>
                <div className="flex flex-wrap gap-2">
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={busy}
                    onClick={() => setConfirmStop(false)}
                  >
                    返回
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant="destructive"
                    data-autoloop-stop="confirm"
                    disabled={busy}
                    onClick={() => void controlQueue("stop")}
                  >
                    确认项目急停
                  </Button>
                </div>
              </div>
            ) : (
              <div className="autoloop-start-queue-options">
                <div>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={busy}
                    onClick={() => void controlQueue(preflight.paused ? "resume" : "pause")}
                  >
                    {preflight.paused ? <Play aria-hidden="true" /> : <Pause aria-hidden="true" />}
                    {preflight.paused ? "恢复领单" : "软暂停"}
                  </Button>
                  <p>{preflight.paused ? "允许项目继续领取新任务" : "暂停领新任务，在途继续"}</p>
                </div>
                <div>
                  <Button
                    type="button"
                    size="sm"
                    variant="destructive-outline"
                    data-autoloop-stop="trigger"
                    disabled={busy || !canEmergencyStop}
                    onClick={() => setConfirmStop(true)}
                  >
                    <Square aria-hidden="true" />
                    急停
                  </Button>
                  <p>
                    {canEmergencyStop ? "暂停领单并请求停止在途任务" : "当前引擎版本未提供项目急停"}
                  </p>
                </div>
              </div>
            )}
          </section>
        )}
        {queueNotice && <p role="status">{queueNotice}</p>}
        {error && (
          <p role="alert" className="text-destructive">
            {error}
          </p>
        )}
      </div>
      <DialogFooter>
        <Button type="button" variant="outline" disabled={busy} onClick={cancel}>
          取消
        </Button>
        <span className="autoloop-start-primary">
          <Button
            type="submit"
            disabled={
              busy ||
              !preflight ||
              preflight.paused ||
              projectStartBlocked ||
              !execution ||
              confirmStop
            }
          >
            {busy ? "处理中…" : label}
          </Button>
        </span>
      </DialogFooter>
    </form>
  );
}
