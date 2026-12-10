// @effect-diagnostics-next-line nodeBuiltinImport:off - Match the persisted SHA-256 digest of the final reply.
import * as NodeCrypto from "node:crypto";
import * as Cause from "effect/Cause";
import * as Config from "effect/Config";
import * as Clock from "effect/Clock";
import * as DateTime from "effect/DateTime";
import * as Schema from "effect/Schema";
import { FetchHttpClient, HttpClient, HttpClientRequest } from "effect/http";
import {
  CommandId,
  MessageId,
  ProviderInstanceId,
  RuntimeRequestId,
  ThreadId,
  type ModelSelection,
  type OrchestrationProjectShell,
  type OrchestrationV2ThreadProjection,
  type OrchestrationV2UserInputQuestion,
} from "@t3tools/contracts";
import { workbenchProfile, workspaceProfileSelection } from "@t3tools/shared/autoLoopStart";
import { resolveProjectSettings } from "@t3tools/shared/projectSettings";
import { resolveNewThreadModelSelection } from "@t3tools/shared/usageLimits";
import * as Effect from "effect/Effect";
import * as FileSystem from "effect/FileSystem";
import * as Option from "effect/Option";
import * as Layer from "effect/Layer";
import * as ServerEnvironment from "../environment/ServerEnvironment.ts";
import * as Project from "../project/ProjectService.ts";
import * as Orchestrator from "../orchestration-v2/Orchestrator.ts";
import { isActiveRun } from "../orchestration-v2/CommandPolicy.ts";
import * as ThreadLaunch from "../orchestration-v2/ThreadLaunchService.ts";
import * as Receipts from "../persistence/OrchestrationCommandReceipts.ts";
import * as ServerSettings from "../serverSettings.ts";
import * as Providers from "../provider/ProviderRegistry.ts";
import {
  engineOrigin,
  environmentIdHeader,
  updateWorkspacePickupStatus,
  workspaceContractPath,
} from "./proxy.ts";
import { prepareAnalysisMessage } from "./taskAnalysisMessage.ts";
import { collectToolEvidence } from "./taskSessionEvidence.ts";
import { TaskSessionCleanup } from "./taskSessionCleanup.ts";
import { taskSessionPhase } from "./taskSessionPhase.ts";

const Profile = Schema.Struct({
  provider: Schema.NonEmptyString,
  model: Schema.NonEmptyString,
  effort: Schema.String,
});
// Engine v1 documents model references as strings. The deployed scheduler also emits profile objects.
const WorkspaceProfile = Schema.Union([Schema.NonEmptyString, Profile]);
const AbsolutePath = Schema.String.check(Schema.isPattern(/^\/[^\u0000]*$/));
const GitCommit = Schema.String.check(Schema.isPattern(/^(?:[0-9a-f]{40}|[0-9a-f]{64})$/));
const Evidence = Schema.Array(Schema.Record(Schema.String, Schema.Unknown));
const PollDiagnostic = Schema.Literals([
  "workbench_owner_unconfigured",
  "workbench_identity_required",
  "workbench_environment_mismatch",
  "project_projection_missing",
]);
const ReportDiagnostic = Schema.Literals([
  ...PollDiagnostic.literals,
  "thread_projection_missing",
  "run_projection_missing",
]);
const diagnosticReason: Record<typeof ReportDiagnostic.Type, string> = {
  workbench_owner_unconfigured: "Engine 尚未配置接单主机",
  workbench_identity_required: "Engine 要求接单主机提供环境身份",
  workbench_environment_mismatch: "当前主机的环境身份与 Engine 配置不符",
  project_projection_missing: "接单主机缺少对应的项目记录",
  thread_projection_missing: "接单主机缺少对应的任务会话",
  run_projection_missing: "接单主机缺少对应的运行记录",
};
const Job = Schema.Struct({
  run: Schema.NullOr(Schema.String),
  attempt: Schema.NonEmptyString,
  fencing_epoch: Schema.optionalKey(Schema.Int),
  resume_worktree: Schema.NullOr(AbsolutePath),
  check_worktree: Schema.NullOr(AbsolutePath),
  task: Schema.NonEmptyString,
  thread: Schema.NonEmptyString,
  status: Schema.NonEmptyString,
  phase: Schema.NullOr(Schema.String),
  root: AbsolutePath,
  profile: WorkspaceProfile,
  fallback: Schema.NullOr(WorkspaceProfile),
  base: Schema.NullOr(GitCommit),
  title: Schema.String,
  request: Schema.String,
  mode: Schema.Literals(["implementation", "import", "regression"]),
  analysis: Schema.Boolean,
  sources: Schema.Record(Schema.String, GitCommit),
  acceptance: Evidence,
  observations: Evidence,
  delivery_deadline_at: Schema.optionalKey(Schema.String),
  business_request: Schema.optionalKey(Schema.String),
  business_answer: Schema.optionalKey(
    Schema.Struct({
      gate: Schema.NonEmptyString,
      value: Schema.NonEmptyString,
      source: Schema.Struct({
        request: Schema.NonEmptyString,
        question_id: Schema.NonEmptyString,
        run: Schema.NonEmptyString,
      }),
    }),
  ),
});
const Queue = Schema.Struct({
  jobs: Schema.Array(Job),
  diagnostic: Schema.optionalKey(PollDiagnostic),
});
const Report = Schema.Struct({
  status: Schema.NonEmptyString,
  diagnostic: Schema.optionalKey(ReportDiagnostic),
}).check(Schema.makeFilter((value) => value.status !== "unavailable" || !!value.diagnostic));

export const decodeWorkspacePoll = Schema.decodeUnknownEffect(Queue);
export const decodeWorkspaceReport = Schema.decodeUnknownEffect(Report);

export function parseWorkspaceProfile(profile: typeof WorkspaceProfile.Type) {
  if (typeof profile !== "string") return profile;
  if (profile === "workspace") return { provider: "workspace", model: "项目默认", effort: "" };
  const match = /^workspace:([^/]+)\/(.+)$/.exec(profile);
  if (match?.[1] && match[2]) return { provider: match[1], model: match[2], effort: "" };
}

function taskInstructions(job: typeof Job.Type) {
  return (
    job.title +
    "\n\n" +
    job.request +
    (job.sources && Object.keys(job.sources).length
      ? "\n原始 Git 材料（路径到提交）" +
        JSON.stringify(job.sources) +
        (job.mode === "import"
          ? "。在工作树逐文件用 git restore --source=<提交> -- <路径> 取原件并提交。"
          : "。按需从本仓库的对应 commit:path 读取。")
      : "") +
    (job.mode === "regression"
      ? "\n请在工作区执行原卡要求的验证。最终答复先用大白话说清通过或未通过、哪条业务结果不满足，再把实际命令、输出和未通过断言放最后。"
      : "") +
    (job.acceptance?.length ? "\n原卡验收条件：" + JSON.stringify(job.acceptance) : "") +
    (job.observations?.length
      ? "\n本卡验收条件：" +
        JSON.stringify(job.observations) +
        "。交付时为每一项调用 autoloop_tasks(action=observe, observation=该项id)，由宿主读取实际结果。"
      : "") +
    (job.analysis
      ? "\n\n请严格按上方正文结构和文末 json 提案格式在最终答复中输出。"
      : "\n\n请在本次任务会话内完成交付并提供实际结果。使用项目已有工具和授权。涉及仓库改动时，在本次独立工作树中提交本卡改动。最终答复先用一两句大白话说清做成了什么、对业务或用户有什么变化，再说明已通过的验收、未验证项和需要人工确认的事；候选提交、文件路径和命令细节放最后。") +
    (!job.analysis && job.mode === "implementation"
      ? "\n\n有最终代码候选时，先提交并确保工作树干净。在本会话调用 autoloop_tasks(action=check)，由宿主解析本卡已绑定的检查，执行或复用通过回执。" +
        "确认回执属于本任务的同一候选且状态为 passed 后，按要求交付观察项，立即调用 autoloop_tasks(action=handoff, summary=...)，简述候选、验收结果和待宿主验收项。" +
        "\n只有须本人决定、会改变交付行为的业务选择才请求用户输入。单题的 header 用 business: 后接选择的影响，给两个或三个具体选项，在推荐项标签末尾加 (Recommended)。默认交互模式没有同步输入工具时，发结构化异步问题，题目格式为 business: 影响 | 具体问题，等待用户选择后继续。工具、环境、构建和测试问题自行恢复。" +
        "宿主接收后停止编辑和测试，正常给出简短最终答复。未取得通过回执或交回不可用时，按上述要求在最终答复交付。无需为提前交回补跑新测试或添加检查。"
      : "")
  );
}

const RECOMMENDED_CHOICE = /\s*\(Recommended\)$/iu;

function nativeBusinessOptions(question: OrchestrationV2UserInputQuestion) {
  return question.options.map((option) => {
    const label = option.label.replace(RECOMMENDED_CHOICE, "");
    return {
      nativeValue: option.value || option.label,
      value: option.value || label,
      label,
      recommended: RECOMMENDED_CHOICE.test(option.label),
    };
  });
}

export function runtimeBusinessChoice(projection: OrchestrationV2ThreadProjection, runId: string) {
  const item = projection.turnItems.findLast(
    (item) =>
      item.runId === runId &&
      item.type === "user_input_request" &&
      projection.runtimeRequests.some(
        (entry) =>
          entry.id === item.requestId &&
          entry.kind === "user_input" &&
          entry.status === "pending" &&
          entry.responseCapability.type !== "not_resumable",
      ),
  );
  if (item?.type !== "user_input_request" || item.questions.length !== 1) return;
  const question = item.questions[0]!;
  const headerImpact = question.header.match(/^business:[ \t]*(.+)$/iu)?.[1]?.trim();
  const inline = question.question.match(/^business:[ \t]*([^\r\n。|]+)(?:\r?\n|。|\|)(.+)$/iu);
  const impact = headerImpact ?? inline?.[1]?.trim();
  const prompt = inline?.[2]?.trim() ?? question.question;
  const line = (value: string, limit: number) =>
    value.length > 0 && value.length <= limit && !/[\p{Cc}\p{Cf}]/u.test(value);
  if (
    !impact ||
    !line(impact, 500) ||
    !line(prompt, 300) ||
    question.multiSelect ||
    question.options.length < 2 ||
    question.options.length > 3
  )
    return;
  const nativeOptions = nativeBusinessOptions(question);
  const recommendations = nativeOptions.filter((option) => option.recommended);
  if (
    recommendations.length !== 1 ||
    nativeOptions.some(({ value, label }) => !line(value, 150) || !line(label, 150))
  )
    return;
  const options = nativeOptions.map(({ value, label }) => ({ value, label }));
  if (new Set(options.map(({ value }) => value)).size !== options.length) return;
  return {
    request: item.requestId,
    question_id: question.id,
    nativeOptions,
    choice: {
      question: prompt,
      impact,
      options,
      recommended: recommendations[0]!.value,
    },
  };
}

function terminalReason(projection: OrchestrationV2ThreadProjection, runId: string | null) {
  const items = projection.turnItems.filter((item) => item.runId === runId);
  const error =
    items.findLast((item) => item.type === "error" && !item.retry) ??
    items.findLast((item) => item.type === "error");
  if (error?.type === "error") {
    const { code, message } = error.failure;
    return code ? `[${code}] ${message}` : message;
  }
  const notice = items.findLast((item) => item.type === "system_notice" && item.level === "error");
  if (notice?.type === "system_notice") return notice.message;
  const notification = items.findLast(
    (item) => item.type === "notification" && item.outcome === "failed",
  );
  if (notification?.type === "notification") return notification.summary;
  return undefined;
}

class WorkspaceRequestError extends Schema.TaggedError<
  WorkspaceRequestError,
  { readonly brand: unique symbol }
>()("WorkspaceRequestError", { message: Schema.String }) {}
const isWorkspaceRequestError = Schema.is(WorkspaceRequestError);

export const workspaceRequest = Effect.fn("AutoLoop.workspaceRequest")(function* (
  path: typeof workspaceContractPath | "workspace/poll" | "workspace/report",
  input?: { readonly environmentId: string; readonly body: object },
) {
  const label =
    path === workspaceContractPath
      ? "核对 Engine 协议版本"
      : path === "workspace/poll"
        ? "读取 Engine 待接任务"
        : "向 Engine 回报接单状态";
  const url = yield* Effect.try({
    try: () => new URL("/api/" + path, engineOrigin()),
    catch: () => new WorkspaceRequestError({ message: "Engine 连接地址配置无效" }),
  });
  const request = input
    ? yield* HttpClientRequest.post(url).pipe(
        HttpClientRequest.setHeader(environmentIdHeader, input.environmentId),
        HttpClientRequest.bodyJson(input.body),
        Effect.mapError(() => new WorkspaceRequestError({ message: `${label}失败，无法编码请求` })),
      )
    : HttpClientRequest.get(url);
  const response = yield* HttpClient.execute(request).pipe(
    Effect.provideService(FetchHttpClient.RequestInit, { redirect: "error", cache: "no-store" }),
    Effect.timeout(path === workspaceContractPath ? "8 seconds" : "55 seconds"),
    Effect.mapError(
      (error) =>
        new WorkspaceRequestError({
          message: `${label}失败，${Cause.isTimeoutError(error) ? "请求超时" : "无法连接"}`,
        }),
    ),
  );
  if (response.status !== 200)
    return yield* new WorkspaceRequestError({ message: `${label}失败（HTTP ${response.status}）` });
  return yield* response.json.pipe(
    Effect.timeout("8 seconds"),
    Effect.mapError(
      (error) =>
        new WorkspaceRequestError({
          message: `${label}失败，${Cause.isTimeoutError(error) ? "读取响应超时" : "响应无效"}`,
        }),
    ),
  );
});

const EngineVersion = Schema.decodeUnknownOption(Schema.Struct({ version: Schema.Number }));
const workspaceVersion = 1;
export const pollWorkspace = Effect.fn("AutoLoop.pollWorkspace")(function* (
  environmentId: string,
  projectRoots: readonly string[],
) {
  const version = Option.getOrUndefined(
    EngineVersion(yield* workspaceRequest(workspaceContractPath)),
  );
  if (version?.version !== workspaceVersion)
    return yield* new WorkspaceRequestError({
      message: `Engine 协议不兼容，工作台要求 v${workspaceVersion}，实际${version ? `为 v${version.version}` : "未返回有效版本"}`,
    });
  return yield* workspaceRequest("workspace/poll", {
    environmentId,
    body: { project_roots: projectRoots },
  }).pipe(
    Effect.flatMap(decodeWorkspacePoll),
    Effect.mapError((error) =>
      error._tag === "WorkspaceRequestError"
        ? error
        : new WorkspaceRequestError({ message: "Engine 接单响应不符合协议 v1" }),
    ),
  );
});

const reportWorkspace = Effect.fn("AutoLoop.reportWorkspace")(function* (
  environmentId: string,
  body: object,
) {
  const result = yield* workspaceRequest("workspace/report", { environmentId, body }).pipe(
    Effect.flatMap(decodeWorkspaceReport),
    Effect.mapError((error) =>
      error._tag === "WorkspaceRequestError"
        ? error
        : new WorkspaceRequestError({ message: "Engine 接单回报响应不符合协议 v1" }),
    ),
  );
  if (result.status === "unavailable" && result.diagnostic) {
    return yield* new WorkspaceRequestError({ message: diagnosticReason[result.diagnostic] });
  }
  return result.status;
});

export const launchTaskSession = Effect.fn("AutoLoop.launchTaskSession")(function* (
  input: ThreadLaunch.ThreadLaunchInput & {
    readonly threadId: ThreadId;
    readonly initialMessage: ThreadLaunch.ThreadLaunchInitialMessage & {
      readonly messageId: MessageId;
    };
  },
) {
  const launches = yield* ThreadLaunch.ThreadLaunchService;
  const orchestrator = yield* Orchestrator.OrchestratorV2;
  const receipts = yield* Receipts.OrchestrationCommandReceiptRepository;
  const { threadId, projectId, commandId, workspaceStrategy } = input;
  const worktreePath =
    input.reuseExistingThread === true && workspaceStrategy.type === "existing_worktree"
      ? workspaceStrategy.worktreePath
      : undefined;
  const messageCommandId = ThreadLaunch.initialMessageCommandId(commandId);
  const launch = launches.launch(input).pipe(Effect.map((result) => result.projection));
  const launchInBoundWorktree =
    worktreePath === undefined
      ? launch
      : launch.pipe(
          Effect.provideService(Orchestrator.SameWorktreeLaunch, {
            commandId,
            messageCommandId,
            projectId,
            worktreePath,
          }),
        );
  const readProjection = orchestrator.getThreadProjection(threadId).pipe(
    Effect.map((projection) => {
      const { thread } = projection;
      if (
        thread.id === threadId &&
        thread.projectId === projectId &&
        thread.deletedAt === null &&
        (worktreePath === undefined || thread.worktreePath === worktreePath)
      ) {
        return projection;
      }
    }),
  );
  const hasOriginalRun = (projection: OrchestrationV2ThreadProjection) =>
    projection.runs.some((run) => run.userMessageId === input.initialMessage.messageId);

  return yield* launchInBoundWorktree.pipe(
    Effect.catch((error) =>
      Effect.gen(function* () {
        const projection = yield* readProjection;
        if (projection && hasOriginalRun(projection)) return projection;
        if (
          error._tag !== "ThreadLaunchError" ||
          worktreePath === undefined ||
          !projection ||
          projection.thread.archivedAt !== null
        )
          return yield* error;

        const claim = Option.getOrUndefined(yield* receipts.getByCommandId({ commandId }));
        if (
          claim?.status !== "accepted" ||
          claim.aggregateKind !== "thread" ||
          claim.aggregateId !== threadId ||
          claim.commandType !== "thread.metadata.update"
        )
          return yield* error;

        const message = yield* receipts.getByCommandId({ commandId: messageCommandId });
        if (Option.isSome(message)) {
          if (message.value.status === "accepted") {
            const latest = yield* readProjection;
            if (latest && hasOriginalRun(latest)) return latest;
          }
          return yield* error;
        }

        if (projection.runs.some((run) => run.status === "queued" || isActiveRun(run)))
          return yield* error;

        // Reuse the accepted claim and the original message command's idempotency key.
        const retried = yield* launchInBoundWorktree.pipe(Effect.catch(() => readProjection));
        if (retried && hasOriginalRun(retried)) return retried;
        return yield* error;
      }).pipe(Effect.mapError(() => error)),
    ),
  );
});

export const layerTaskSessions = Layer.effectDiscard(
  Effect.gen(function* () {
    if (Option.isNone(yield* Config.option(Config.String("T3_AUTOLOOP_URL")))) return;
    const projects = yield* Project.ProjectService;
    const orchestrator = yield* Orchestrator.OrchestratorV2;
    const settings = yield* ServerSettings.ServerSettingsService;
    const providers = yield* Providers.ProviderRegistry;
    const fs = yield* FileSystem.FileSystem;
    const environment = yield* ServerEnvironment.ServerEnvironmentIdentity;
    const environmentId = yield* environment.getEnvironmentId;
    const cleanup = Option.getOrUndefined(yield* Effect.serviceOption(TaskSessionCleanup));
    let closeoutAllowed = false;
    let lastLoggedFailure: string | undefined;
    const recordFailure = Effect.fn("AutoLoop.recordPickupFailure")(function* (reason: string) {
      updateWorkspacePickupStatus({ pollState: "problem", lastFailureReason: reason });
      if (lastLoggedFailure !== reason) {
        lastLoggedFailure = reason;
        yield* Effect.logWarning("AutoLoop workspace pickup", reason);
      }
    });
    if (cleanup) {
      yield* Effect.forkScoped(
        Effect.forever(
          Effect.gen(function* () {
            if (closeoutAllowed) {
              yield* projects.listShells().pipe(
                Effect.flatMap(cleanup),
                Effect.catch(() =>
                  Effect.logWarning("AutoLoop could not read task closeout status"),
                ),
              );
            }
            yield* Effect.sleep("1 minute");
          }),
        ),
      );
    }
    const handle = Effect.fn("AutoLoop.synchronizeSession")(function* (
      job: typeof Job.Type,
      project: OrchestrationProjectShell | undefined,
      noteFailure: (reason: string) => Effect.Effect<void>,
    ) {
      const binding = {
        task: job.task,
        thread: job.thread,
        attempt: job.attempt,
        ...(job.fencing_epoch === undefined ? {} : { fencing_epoch: job.fencing_epoch }),
      };
      const unavailable = Effect.fn("AutoLoop.reportUnavailableSession")(function* (
        issue:
          | "project_projection_missing"
          | "thread_projection_missing"
          | "run_projection_missing",
      ) {
        yield* noteFailure(diagnosticReason[issue]);
        return yield* reportWorkspace(environmentId, {
          ...binding,
          status: "unavailable",
          run: job.run ?? null,
          issue,
        });
      });
      if (!project) return yield* unavailable("project_projection_missing");

      const threadId = ThreadId.make(job.thread);
      // A fresh Engine attempt owns a unique thread. A repair reuses it and keys its message by attempt.
      const identity = job.resume_worktree ? job.thread + "-" + job.attempt : job.thread;
      const messageId = MessageId.make("autoloop-" + identity);
      const shell = yield* orchestrator.getThreadShell(threadId);
      if (
        (shell &&
          (shell.id !== threadId || shell.projectId !== project.id || shell.deletedAt !== null)) ||
        (!shell && (job.status !== "starting" || job.run || job.resume_worktree))
      )
        return yield* unavailable("thread_projection_missing");
      const projection = shell ? yield* orchestrator.getThreadProjection(threadId) : undefined;
      if (
        projection &&
        (projection.thread.id !== threadId ||
          projection.thread.projectId !== project.id ||
          projection.thread.deletedAt !== null ||
          (job.resume_worktree && projection.thread.worktreePath !== job.resume_worktree))
      )
        return yield* unavailable("thread_projection_missing");
      const run = projection?.runs.find(
        (run) =>
          run.threadId === threadId &&
          run.userMessageId === messageId &&
          (!job.run || run.id === job.run),
      );
      const answered = projection?.runtimeRequests.find(
        (request) => request.id === job.business_request && request.status !== "pending",
      );
      const answeredItem = projection?.turnItems.findLast(
        (item) =>
          item.type === "user_input_request" &&
          item.requestId === answered?.id &&
          item.runId === run?.id,
      );
      const answerQuestion =
        answeredItem?.type === "user_input_request" ? answeredItem.questions[0] : undefined;
      const answerValue = answerQuestion && answered?.answers?.[answerQuestion.id];
      const businessValue =
        answerQuestion &&
        nativeBusinessOptions(answerQuestion).find(
          (option) => option.nativeValue === answerValue || option.value === answerValue,
        )?.value;
      const businessResponse = answered
        ? { request: answered.id, value: businessValue ?? null }
        : undefined;
      const catalog = yield* providers.getProviders;
      const providerFor = (instanceId: string) =>
        catalog.find((provider) => provider.instanceId === instanceId);
      const toSelection = (reference: typeof WorkspaceProfile.Type) => {
        const profile = parseWorkspaceProfile(reference);
        return (
          profile &&
          workspaceProfileSelection(
            { ...profile, provider: ProviderInstanceId.make(profile.provider) },
            providerFor(profile.provider),
          )
        );
      };
      const pickup = job.status === "starting" && !job.run;
      const report = Effect.fn("AutoLoop.reportSession")(function* (
        status: "running" | "waiting" | "stopped" | "review" | "failed",
        runId?: string,
        reason?: string,
        selection?: ModelSelection,
        delivery?: object,
        progress?: {
          readonly phase: string;
          readonly worktree?: string;
          readonly interruption?: "provider_exit" | "host_restart";
          readonly business_question?: Omit<
            NonNullable<ReturnType<typeof runtimeBusinessChoice>>,
            "nativeOptions"
          >;
        },
      ) {
        if (pickup && (status === "failed" || status === "stopped")) {
          yield* noteFailure(reason?.slice(0, 500) || "任务会话启动失败");
        }
        const reportedTurn =
          run && run.id === runId && projection
            ? projection.providerTurns.findLast(
                (turn) =>
                  turn.model &&
                  turn.runAttemptId === run.activeAttemptId &&
                  turn.nodeId === run.rootNodeId,
              )
            : undefined;
        const acknowledged = yield* reportWorkspace(environmentId, {
          ...binding,
          status,
          ...progress,
          run: runId,
          reason,
          ...(run?.id === runId && run?.startedAt && run.completedAt
            ? {
                execution_interval: {
                  started_at: DateTime.formatIso(run.startedAt),
                  ended_at: DateTime.formatIso(run.completedAt),
                },
              }
            : {}),
          ...(delivery ? { delivery } : {}),
          ...(businessResponse ? { business_response: businessResponse } : {}),
          ...(selection
            ? {
                selected_profile: workbenchProfile(selection, providerFor(selection.instanceId)),
                ...(run && reportedTurn?.model
                  ? {
                      actual_profile: {
                        provider: run.providerInstanceId,
                        model: reportedTurn.model,
                      },
                      actual_profile_source: "provider_turn",
                    }
                  : {}),
              }
            : {}),
        });
        if (!pickup || !runId || status === "failed" || status === "stopped") return;
        if (acknowledged !== (status === "review" ? "checking" : status))
          return yield* noteFailure("Engine 尚未确认任务接单");
        updateWorkspacePickupStatus({ lastSuccessAt: DateTime.formatIso(yield* DateTime.now) });
      });
      if (!projection || !run) {
        if (
          job.status !== "starting" ||
          job.run ||
          (shell && !(job.resume_worktree && job.attempt))
        )
          return yield* unavailable("run_projection_missing");
        if (job.resume_worktree) {
          const worktree = yield* fs.stat(job.resume_worktree).pipe(Effect.option);
          if (
            projection?.thread.archivedAt !== null ||
            Option.getOrUndefined(worktree)?.type !== "Directory"
          )
            return yield* unavailable("thread_projection_missing");
        }
        const defaults = resolveProjectSettings(
          yield* settings.getSettings,
          project.id,
          project,
        ).settings;
        const profile = parseWorkspaceProfile(job.profile);
        if (!profile) return yield* report("failed", undefined, "Engine 返回了无法识别的执行模型");
        const selection =
          profile.provider === "workspace"
            ? resolveNewThreadModelSelection({
                defaultSelection:
                  defaults.defaultModelSelection ??
                  (job.fallback ? (toSelection(job.fallback) ?? null) : null),
                fallbackSelection: defaults.fallbackModelSelection,
                providers: catalog,
                now: yield* Clock.currentTimeMillis,
                settings: defaults,
                projectId: project.id,
              }).selection
            : toSelection(profile);
        if (!selection)
          return yield* report("failed", undefined, "项目尚未选择模型，请指定一个执行 Agent");
        if (
          projection?.runs.some((run) =>
            ["preparing", "queued", "starting", "running", "waiting"].includes(run.status),
          )
        )
          return;
        const strategy =
          shell && job.resume_worktree
            ? { type: "existing_worktree" as const, worktreePath: job.resume_worktree }
            : job.base
              ? { type: "worktree" as const, baseRef: job.base, startFromOrigin: false }
              : { type: "root" as const };
        const text = taskInstructions(job);
        const message = job.analysis
          ? prepareAnalysisMessage(threadId, messageId, text)
          : Effect.succeed({ messageId, text, attachments: [] });
        const result = yield* message.pipe(
          Effect.flatMap((initialMessage) =>
            launchTaskSession({
              commandId: CommandId.make("autoloop-launch-" + identity),
              reuseExistingThread: Boolean(shell),
              threadId,
              projectId: project.id,
              title: job.title,
              titleRenamed: true,
              modelSelection: selection,
              runtimeMode: defaults.defaultRuntimeMode,
              interactionMode: job.analysis ? "plan" : "default",
              workspaceStrategy: strategy,
              createdBy: "agent",
              creationSource: "mcp",
              initialMessage,
            }),
          ),
          Effect.match({ onSuccess: (value) => ({ value }), onFailure: (error) => ({ error }) }),
        );
        if ("error" in result) {
          // The initial message may already have acquired a durable run before the
          // launch transport failed. Only that run can recover this request.
          if (yield* orchestrator.getThreadShell(threadId)) {
            const existing = yield* orchestrator.getThreadProjection(threadId);
            const saved = existing.runs.find((r) => r.userMessageId === messageId);
            if (saved)
              return yield* report(
                "running",
                saved.id,
                undefined,
                saved.modelSelection,
                undefined,
                { phase: taskSessionPhase(existing, saved) },
              );
          }
          return yield* report("failed", undefined, result.error.message);
        }
        const saved = result.value.runs.find((r) => r.userMessageId === messageId);
        if (!saved)
          return yield* report(
            "failed",
            undefined,
            terminalReason(result.value, null) ?? "任务会话已创建，首条消息没有生成运行记录",
          );
        return yield* report("running", saved.id, undefined, saved.modelSelection, undefined, {
          phase: taskSessionPhase(result.value, saved),
          ...(result.value.thread.worktreePath
            ? { worktree: result.value.thread.worktreePath }
            : {}),
        });
      }
      if (
        job.status === "stopping" &&
        ["queued", "preparing", "starting", "running", "waiting"].includes(run.status)
      ) {
        yield* orchestrator.dispatch({
          type: "run.interrupt",
          commandId: CommandId.make("autoloop-stop-" + run.id),
          threadId,
          runId: run.id,
        });
        return;
      }
      if (run.status === "completed") {
        const final = projection.turnItems.findLast(
          (item) =>
            item.type === "assistant_message" &&
            item.runId === run.id &&
            item.delivery !== "async" &&
            !item.streaming &&
            item.status === "completed" &&
            (item.phase === "final_answer" || item.phase == null),
        );
        const answer = final?.type === "assistant_message" ? final : undefined;
        const fullText =
          answer?.text.trim() ||
          (answer
            ? projection.messages
                .find(
                  (m) =>
                    m.id === answer.messageId &&
                    m.runId === run.id &&
                    m.role === "assistant" &&
                    !m.streaming,
                )
                ?.text.trim()
            : "");
        return yield* report("review", run.id, undefined, run.modelSelection, {
          worktree: projection.thread.worktreePath,
          ...(job.mode === "regression"
            ? {
                commands: projection.turnItems
                  .flatMap((item) =>
                    item.runId === run.id &&
                    item.type === "command_execution" &&
                    !item.monitor &&
                    (item.status === "completed" || item.status === "failed")
                      ? [
                          {
                            item: item.id,
                            command: item.input.slice(0, 240),
                            exit_code: item.exitCode ?? null,
                            status: item.status,
                          },
                        ]
                      : [],
                  )
                  .slice(-8),
              }
            : {}),
          tools: collectToolEvidence(projection, run.id).map((item) => item.toolItem),
          ...(answer && fullText
            ? {
                message: {
                  id: answer.messageId,
                  preview: Array.from(fullText)
                    .slice(0, job.analysis ? 2600 : 800)
                    .join(""),
                  sha256: NodeCrypto.createHash("sha256").update(fullText).digest("hex"),
                  bytes: Buffer.byteLength(fullText),
                },
              }
            : {}),
        });
      }
      const businessQuestion = isActiveRun(run)
        ? runtimeBusinessChoice(projection, run.id)
        : undefined;
      const state =
        businessQuestion || run.status === "waiting"
          ? "waiting"
          : run.status === "failed"
            ? "failed"
            : ["cancelled", "interrupted", "rolled_back"].includes(run.status)
              ? "stopped"
              : "running";
      const reason =
        state === "waiting"
          ? "执行者正在等待输入，可在任务会话中处理"
          : state === "failed"
            ? (terminalReason(projection, run.id) ??
              `${run.providerInstanceId} 已将运行标为失败，未返回错误详情`)
            : state === "stopped"
              ? "任务执行已停止"
              : "";
      const phase = taskSessionPhase(projection, run);
      const worktree = projection.thread.worktreePath;
      const active = state === "running" || state === "waiting";
      const needsWorktreeBinding = active && job.check_worktree === null && worktree !== null;
      const businessAnswer = job.business_answer;
      const selectedOption = businessQuestion?.nativeOptions.find(
        (option) => option.value === businessAnswer?.value,
      );
      if (
        selectedOption &&
        state === "waiting" &&
        businessAnswer?.source.run === run.id &&
        businessQuestion?.request === businessAnswer.source.request &&
        businessQuestion.question_id === businessAnswer.source.question_id
      ) {
        yield* orchestrator.dispatch({
          type: "runtime-request.respond",
          commandId: CommandId.make("autoloop-choice-" + businessAnswer.gate),
          threadId,
          requestId: RuntimeRequestId.make(businessAnswer.source.request),
          answers: { [businessAnswer.source.question_id]: selectedOption.nativeValue },
        });
        return;
      }
      if (
        job.status !== state ||
        job.phase !== phase ||
        !job.run ||
        needsWorktreeBinding ||
        (businessQuestion && businessQuestion.request !== job.business_request) ||
        (job.business_request && businessResponse)
      ) {
        const interruption =
          !active &&
          job.status !== "stopping" &&
          run.runtimeLoss &&
          run.completedAt &&
          !projection.turnItems.some(
            (item) => item.runId === run.id && item.type === "run_interrupt_request",
          ) &&
          !projection.runs.some(
            (other) => other.id !== run.id && (other.status === "queued" || isActiveRun(other)),
          )
            ? run.runtimeLoss
            : undefined;
        yield* report(state, run.id, reason, run.modelSelection, undefined, {
          phase,
          ...(worktree ? { worktree } : {}),
          ...(interruption ? { interruption } : {}),
          ...(businessQuestion
            ? {
                business_question: {
                  request: businessQuestion.request,
                  question_id: businessQuestion.question_id,
                  choice: businessQuestion.choice,
                },
              }
            : {}),
        });
      }
    });
    const poll = Effect.gen(function* () {
      const localProjects = new Map(
        (yield* projects.listShells())
          .filter((project) => project.archivedAt == null)
          .map((project) => [project.workspaceRoot, project] as const),
      );
      const { jobs, diagnostic } = yield* pollWorkspace(environmentId, [...localProjects.keys()]);
      closeoutAllowed = !diagnostic;
      let pollFailed = false;
      const noteFailure = Effect.fn("AutoLoop.notePollFailure")(function* (reason: string) {
        if (pollFailed) return;
        pollFailed = true;
        yield* recordFailure(reason);
      });
      if (diagnostic) {
        yield* noteFailure(diagnosticReason[diagnostic]);
        if (diagnostic !== "project_projection_missing") return;
      }
      yield* Effect.forEach(
        jobs,
        (job) =>
          handle(job, localProjects.get(job.root), noteFailure).pipe(
            Effect.catch((error) =>
              noteFailure(isWorkspaceRequestError(error) ? error.message : "无法同步任务会话"),
            ),
          ),
        { concurrency: 4, discard: true },
      );
      if (pollFailed) return;
      lastLoggedFailure = undefined;
      const pollAt = DateTime.formatIso(yield* DateTime.now);
      updateWorkspacePickupStatus({
        pollState: jobs.length === 0 ? "idle" : "healthy",
        lastPollAt: pollAt,
        ...(jobs.length === 0 ? { lastEmptyPollAt: pollAt } : {}),
      });
    });
    yield* Effect.forkScoped(
      Effect.forever(
        poll.pipe(
          Effect.catch((error) => {
            closeoutAllowed = false;
            return recordFailure(
              isWorkspaceRequestError(error) ? error.message : "无法读取本机项目记录",
            );
          }),
          Effect.andThen(Effect.sleep("2 seconds")),
        ),
      ),
    );
  }),
).pipe(Layer.provide(FetchHttpClient.layer));
