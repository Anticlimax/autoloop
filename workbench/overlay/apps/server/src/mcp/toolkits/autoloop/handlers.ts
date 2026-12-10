// @effect-diagnostics-next-line nodeBuiltinImport:off - Stable request IDs require a synchronous SHA-256 digest.
import * as NodeCrypto from "node:crypto";
// @effect-diagnostics-next-line nodeBuiltinImport:off - Compare persisted JSON forms without depending on field order.
import { isDeepStrictEqual } from "node:util";
import { MessageId, OrchestratorMcpFailure } from "@t3tools/contracts";
import { isAutoLoopConsultationThread } from "@t3tools/shared/autoLoopConsultation";
import { workspaceStartAgent } from "@t3tools/shared/autoLoopStart";
import * as Effect from "effect/Effect";
import * as FileSystem from "effect/FileSystem";
import { FetchHttpClient, HttpClient, HttpClientRequest } from "effect/http";
import * as Option from "effect/Option";
import * as Schema from "effect/Schema";
import { engineOrigin, environmentIdHeader } from "../../../autoloop/proxy.ts";
import * as ServerEnvironment from "../../../environment/ServerEnvironment.ts";
import * as Orchestrator from "../../../orchestration-v2/Orchestrator.ts";
import * as Project from "../../../project/ProjectService.ts";
import * as Providers from "../../../provider/ProviderRegistry.ts";
import * as McpInvocationContext from "../../McpInvocationContext.ts";
import * as McpToolAccess from "../../McpToolAccess.ts";
import { assertBroadestAccess, assertLiveCaller, loadCaller } from "../../threadAccess.ts";
import { AutoLoopToolkit } from "./tools.ts";

const failure = (message: string) =>
  new OrchestratorMcpFailure({ code: "invalid_request", message });
const key = (parts: unknown) =>
  NodeCrypto.createHash("sha256").update(JSON.stringify(parts)).digest("hex").slice(0, 32);

const Projects = Schema.Struct({
  projects: Schema.Array(Schema.Struct({ slug: Schema.String, repo_path: Schema.String })),
});
const decodeEngineError = Schema.decodeUnknownOption(
  Schema.Struct({
    error: Schema.String,
    code: Schema.optional(Schema.String),
  }),
);
const decodeProjects = Schema.decodeUnknownEffect(Projects);
const decodeWorkspaceAgents = Schema.decodeUnknownOption(
  Schema.Struct({ workspace_sessions: Schema.optional(Schema.Boolean) }),
);

const request = Effect.fn("AutoLoopRequirement.request")(function* (
  path: string,
  body?: object,
  environmentId?: string,
) {
  const run = Effect.gen(function* () {
    const url = yield* Effect.try({
      try: () => new URL("/api/" + path, engineOrigin()),
      catch: () => failure("Invalid AutoLoop Engine URL."),
    });
    const outgoing =
      body === undefined
        ? HttpClientRequest.get(url)
        : yield* HttpClientRequest.post(url).pipe(HttpClientRequest.bodyJson(body));
    const response = yield* HttpClient.execute(
      environmentId === undefined
        ? outgoing
        : HttpClientRequest.setHeader(outgoing, environmentIdHeader, environmentId),
    );
    return {
      status: response.status,
      data: yield* response.json.pipe(Effect.orElseSucceed(() => null)),
    };
  });
  return yield* run.pipe(
    Effect.provideService(FetchHttpClient.RequestInit, { redirect: "error" }),
    Effect.provide(FetchHttpClient.layer),
    Effect.timeout(
      path === "workspace/check"
        ? "120 seconds"
        : path === "workspace/observe"
          ? "35 seconds"
          : "8 seconds",
    ),
    Effect.mapError(() =>
      failure(
        path === "workspace/check"
          ? "AutoLoop host check did not return a result. The host may still be running it."
          : path === "workspace/handoff"
            ? "AutoLoop handoff did not return a result. Read the task status before retrying."
            : "AutoLoop did not return a result. Read the current requirement before retrying.",
      ),
    ),
  );
});

const taskHref = (project: string, task: string) =>
  `/autoloop#/projects/${encodeURIComponent(project)}/${encodeURIComponent(task)}`;

const engineDetail = (result: { status: number; data: unknown }) =>
  Option.getOrElse(
    Option.map(decodeEngineError(result.data), (body) => body.error),
    () => `AutoLoop returned HTTP ${result.status}.`,
  );

const decodeDraft = Schema.decodeUnknownOption(
  Schema.Struct({
    current_version: Schema.Int,
    form: Schema.Unknown,
    plan: Schema.Struct({ can_confirm: Schema.Boolean }),
    receipt: Schema.NullOr(
      Schema.Struct({
        task_key: Schema.String,
        members: Schema.optional(Schema.Array(Schema.Struct({ task_key: Schema.String }))),
      }),
    ),
  }),
);

const decodeReceipt = Schema.decodeUnknownOption(
  Schema.Struct({
    receipt: Schema.Struct({
      task_key: Schema.String.check(Schema.isPattern(/^[a-f0-9]{64}$/)),
    }),
  }),
);

const readRequirement = Effect.fn("AutoLoopRequirement.read")(function* (path: string) {
  const result = yield* request(path);
  if (result.status === 404) return { state: "no_draft" };
  if (result.status !== 200)
    return yield* failure("AutoLoop could not read the current requirement.");
  const receipt = decodeReceipt(result.data);
  if (Option.isNone(receipt)) return result.data;
  const execution = yield* request("tasks/" + receipt.value.receipt.task_key).pipe(Effect.option);
  return {
    requirement: result.data,
    execution:
      Option.isSome(execution) && execution.value.status === 200 ? execution.value.data : null,
  };
});

const make = Effect.gen(function* () {
  const orchestrator = yield* Orchestrator.OrchestratorV2;
  const projects = yield* Project.ProjectService;
  const environment = yield* ServerEnvironment.ServerEnvironmentIdentity;
  const boundProject = Effect.fn("AutoLoop.project")(function* (
    projectId: Parameters<typeof projects.getById>[0],
  ) {
    const project = yield* projects.getById(projectId).pipe(
      Effect.map(Option.getOrUndefined),
      Effect.mapError(() => failure("Could not read the current project.")),
    );
    if (!project) return yield* failure("Open a Git project before shaping a requirement.");
    const fs = yield* FileSystem.FileSystem;
    const repo = yield* fs
      .realPath(project.workspaceRoot)
      .pipe(Effect.mapError(() => failure("Could not resolve the current project directory.")));
    const registered = yield* request("projects");
    const list = yield* decodeProjects(registered.data).pipe(
      Effect.mapError(() => failure("Could not read the registered AutoLoop projects.")),
    );
    const target = list.projects.find((item) => item.repo_path === repo);
    if (!target)
      return yield* failure("Connect this Git project in the AutoLoop project settings first.");
    return target;
  });
  const boardShape = Schema.Struct({
    columns: Schema.Array(
      Schema.Struct({
        tasks: Schema.Array(
          Schema.Struct({ task_key: Schema.String, task_number: Schema.optional(Schema.String) }),
        ),
      }),
    ),
  });
  const activeUserMessage = Effect.fn("AutoLoop.activeUserMessage")(function* (
    thread: NonNullable<Effect.Success<ReturnType<typeof orchestrator.getThreadShell>>>,
  ) {
    if (!thread.activeRunId) return undefined;
    const { runs } = yield* orchestrator
      .getThreadRecords(thread.id, ["runs"], {
        runIds: [thread.activeRunId],
      })
      .pipe(Effect.mapError(() => failure("Could not read the active conversation run.")));
    const messageId = runs[0]?.userMessageId;
    if (!messageId) return undefined;
    const messages = yield* orchestrator
      .getMessagesById(thread.id, [messageId])
      .pipe(Effect.mapError(() => failure("Could not read the current user message.")));
    const message = messages.get(messageId);
    if (
      message?.role !== "user" ||
      message.senderThreadId ||
      message.linkedSender ||
      message.notification ||
      message.scheduledTaskId ||
      message.delegatedCompletion ||
      message.idleCompaction ||
      message.workflowScript
    )
      return undefined;
    return message;
  });
  return {
    autoloop_tasks: McpToolAccess.actsAsCaller(
      Effect.fn("AutoLoopTasks.handle")(function* (input) {
        const scope = yield* McpInvocationContext.requireMcpCapability("orchestration");
        const { thread: caller } = yield* McpInvocationContext.requireThreadScope(
          scope,
          "AutoLoop tasks",
        );
        const thread = yield* orchestrator
          .getThreadShell(caller.threadId)
          .pipe(Effect.mapError(() => failure("Current conversation unavailable.")));
        if (!thread || thread.deletedAt !== null)
          return yield* failure("Current conversation unavailable.");
        if (
          isAutoLoopConsultationThread(caller.threadId) &&
          input.action !== "read" &&
          input.action !== "list"
        ) {
          return yield* failure(
            "This task consultation can only read AutoLoop. Open a project chat to request changes.",
          );
        }
        if (input.action === "check" || input.action === "handoff") {
          const handoff = input.action === "handoff";
          if (caller.subagent)
            return yield* failure(
              handoff
                ? "Hand off from the main AutoLoop task conversation."
                : "Run host checks from the main AutoLoop task conversation.",
            );
          if (!thread.activeRunId)
            return yield* failure(`This conversation has no active T3 run to ${input.action}.`);
          if (!thread.worktreePath)
            return yield* failure(`This conversation has no task worktree to ${input.action}.`);
          const context = {
            thread: caller.threadId,
            run: thread.activeRunId,
            worktree: thread.worktreePath,
          };
          const environmentId = yield* environment.getEnvironmentId;
          if (handoff) {
            if (!input.summary) return yield* failure("Provide a summary of the handoff results.");
            const result = yield* request(
              "workspace/handoff",
              { ...context, summary: input.summary },
              environmentId,
            );
            const error = decodeEngineError(result.data);
            if (result.status === 404 || result.status === 405) {
              const detail = Option.isSome(error) ? ` ${error.value.error}` : "";
              return yield* failure(
                `AutoLoop handoff unavailable (HTTP ${result.status}).${detail} Finish the conversation normally.`,
              );
            }
            if (result.status < 200 || result.status >= 300)
              return yield* failure(
                Option.isSome(error)
                  ? error.value.error
                  : `AutoLoop handoff returned HTTP ${result.status}.`,
              );
            if (result.data === null)
              return yield* failure("AutoLoop Engine returned an empty handoff result.");
            return result.data;
          }
          const result = yield* request("workspace/check", context, environmentId);
          if (result.status === 404 || result.status === 405)
            return yield* failure(
              "This AutoLoop Engine version does not support task-session host checks. Update AutoLoop Engine.",
            );
          if (result.status !== 200) {
            const error = decodeEngineError(result.data);
            return yield* failure(
              Option.isSome(error)
                ? error.value.error
                : `AutoLoop host check returned HTTP ${result.status}.`,
            );
          }
          if (result.data === null)
            return yield* failure("AutoLoop Engine returned an empty host check result.");
          return result.data;
        }
        if (input.action === "observe") {
          if (!input.observation) return yield* failure("Choose an observation id from this task.");
          const result = yield* request(
            "workspace/observe",
            { thread: caller.threadId, observation: input.observation },
            yield* environment.getEnvironmentId,
          );
          if (result.status !== 200) {
            const message = decodeEngineError(result.data);
            return yield* failure(
              Option.isSome(message) ? message.value.error : "Observation unavailable.",
            );
          }
          return result.data;
        }
        const writing =
          input.action === "create" ||
          input.action === "update" ||
          input.action === "start" ||
          input.action === "pause" ||
          input.action === "resume" ||
          input.action === "stop";
        if (writing && (caller.subagent || thread.interactionMode === "plan"))
          return yield* failure("Write task cards from the main conversation outside plan mode.");
        const target = yield* boundProject(thread.projectId);
        const base = "projects/" + encodeURIComponent(target.slug);
        if (input.action === "preflight") {
          const result = yield* request(base + "/preflight");
          if (result.status !== 200) return yield* failure("Could not read project preflight.");
          return result.data;
        }
        if (input.action === "pause" || input.action === "resume") {
          yield* assertBroadestAccess(yield* loadCaller(), "control AutoLoop project pick-up");
          const result = yield* request(base + "/queue", { action: input.action });
          if (result.status !== 200) return yield* failure("Could not update project pick-up.");
          return result.data;
        }
        if (input.action === "agents") {
          const result = yield* request("agents");
          if (result.status !== 200) return yield* failure("Could not list AutoLoop agents.");
          return result.data;
        }
        if (input.action === "start") {
          if (!input.request_key)
            return yield* failure("Provide a stable request_key to start this task or project.");
          yield* assertBroadestAccess(yield* loadCaller(), "start AutoLoop execution");
          let agent: { agent: string; effort?: string } = { agent: input.agent ?? "auto" };
          if (input.agent === undefined) {
            const catalog = yield* request("agents");
            if (catalog.status !== 200) return yield* failure("Could not list AutoLoop agents.");
            const workspace = Option.getOrUndefined(decodeWorkspaceAgents(catalog.data));
            if (workspace?.workspace_sessions) {
              const selection = thread.modelSelection;
              const registry = Option.getOrUndefined(
                yield* Effect.serviceOption(Providers.ProviderRegistry),
              );
              const providers = registry ? yield* registry.getProviders : [];
              agent = workspaceStartAgent(
                selection,
                providers.find((provider) => provider.instanceId === selection.instanceId),
              );
            }
          }
          const result = yield* request(base + "/start", {
            ...agent,
            key: key([caller.threadId, input.request_key]),
            ...(input.task ? { task: input.task } : {}),
          });
          if (result.status !== 200) {
            const error = decodeEngineError(result.data);
            return yield* failure(
              Option.getOrElse(
                Option.map(error, (body) => body.error),
                () =>
                  "AutoLoop start returned HTTP " +
                  result.status +
                  ". Check the card or board before retrying.",
              ),
            );
          }
          return result.data;
        }
        if (input.action === "create") {
          if (!input.cards?.length) return yield* failure("Provide at least one card.");
          const batch =
            input.cards.length > 1 &&
            (input.cards.every((card) => card.lane === undefined || card.lane === "run_queue") ||
              input.cards.filter((card) => card.lane === "run_queue").length > 1);
          if (batch && !input.manual_backlog) {
            return {
              state: "plan_required",
              message:
                "No cards were written. Read project_context and reconcile existing cards. For authorized development use execute, or use draft for a plan only. Translate the candidate cards into the requirement form, keeping their acceptance and real dependencies.",
              next: { tool: "autoloop_requirement", action: "project_context" },
              candidate_cards: input.cards,
            };
          }
          if (input.manual_backlog && input.cards.some((card) => card.lane === "run_queue")) {
            return yield* failure("Manual Backlog cards cannot enter the execution queue.");
          }
          const scopedKey = (value: string) => key([caller.threadId, value]);
          const cards = input.cards.map((card) => ({
            ...card,
            key: scopedKey(card.key),
            after: card.after?.map(scopedKey) ?? [],
          }));
          const result = yield* request(base + "/backlog", { cards });
          if (result.status !== 200)
            return yield* failure(
              "Could not create cards (HTTP " +
                result.status +
                "). Reuse the same creation keys and content when retrying.",
            );
          return result.data;
        }
        const board = yield* request(base + "/board");
        if (board.status !== 200)
          return yield* failure("Could not read the current project board.");
        if (input.action === "list") return board.data;
        const parsed = yield* Schema.decodeUnknownEffect(boardShape)(board.data).pipe(
          Effect.mapError(() => failure("Invalid board response.")),
        );
        if (!input.task) return yield* failure("Provide the task number or task key.");
        const item = parsed.columns
          .flatMap((column) => column.tasks)
          .find((card) => card.task_key === input.task || card.task_number === input.task);
        if (!item) return yield* failure("Task not found on this project board.");
        if (input.action === "stop") {
          if (!input.request_key) return yield* failure("Provide a stable stop request_key.");
          yield* assertBroadestAccess(yield* loadCaller(), "stop this AutoLoop task");
          const result = yield* request(
            base + "/tasks/" + encodeURIComponent(item.task_key) + "/stop",
            { key: key([caller.threadId, input.request_key]) },
          );
          if (result.status !== 200) {
            const error = decodeEngineError(result.data);
            return yield* failure(
              Option.getOrElse(
                Option.map(error, (body) => body.error),
                () => "AutoLoop stop returned HTTP " + result.status + ".",
              ),
            );
          }
          return result.data;
        }
        const path = "tasks/" + encodeURIComponent(item.task_key);
        if (
          input.action === "update" &&
          (!input.version || !input.changes || !Object.keys(input.changes).length)
        )
          return yield* failure("Read the task first and supply its version and changed fields.");
        const result =
          input.action === "read"
            ? yield* request(path)
            : yield* request(path + "/update", { version: input.version, changes: input.changes });
        if (result.status !== 200)
          return yield* failure(
            "Task request returned HTTP " +
              result.status +
              ". Read the latest card before retrying.",
          );
        return result.data;
      }),
    ),
    autoloop_requirement: McpToolAccess.actsAsCaller(
      Effect.fn("AutoLoopRequirement.handle")(function* (input) {
        const scope = yield* McpInvocationContext.requireMcpCapability("orchestration");
        const { thread: caller } = yield* McpInvocationContext.requireThreadScope(
          scope,
          "AutoLoop requirements",
        );
        if (caller.subagent)
          return yield* failure("Shape requirements from the main conversation.");
        const thread = yield* orchestrator
          .getThreadShell(caller.threadId)
          .pipe(Effect.mapError(() => failure("Could not read the current thread.")));
        if (!thread || thread.deletedAt !== null)
          return yield* failure("The current thread is unavailable.");
        if (
          isAutoLoopConsultationThread(caller.threadId) &&
          input.action !== "read" &&
          input.action !== "project_context"
        ) {
          return yield* failure(
            "This task consultation can only read AutoLoop. Open a project chat to request changes.",
          );
        }
        const id = key(["t3-autoloop", caller.threadId]);
        if (input.action === "project_context") {
          const target = yield* boundProject(thread.projectId);
          const result = yield* request(
            "projects/" + encodeURIComponent(target.slug) + "/planning-context",
          );
          if (result.status !== 200)
            return yield* failure("Could not read project planning context.");
          return result.data;
        }
        if (input.action === "propose") {
          const proposal = input.proposal;
          if (!proposal)
            return yield* failure("Provide the graph revision and board changes to preview.");
          const target = yield* boundProject(thread.projectId);
          const result = yield* request("intake/board-proposal", {
            ...proposal,
            project: target.slug,
            key: key([id, "board-proposal", proposal]),
          });
          if (result.status >= 200 && result.status < 300) return result.data;
          const error = decodeEngineError(result.data);
          return yield* failure(
            Option.isSome(error)
              ? error.value.error
              : `Board proposal returned HTTP ${result.status}.`,
          );
        }
        if (input.action === "apply_proposal") {
          if (thread.interactionMode === "plan") {
            return yield* failure("Switch out of plan mode before applying a board proposal.");
          }
          const apply = input.apply_proposal;
          if (!apply) {
            return yield* failure(
              "Provide proposal_key, revision, and selected_indices to apply a saved board proposal.",
            );
          }
          yield* assertBroadestAccess(yield* loadCaller(), "apply an AutoLoop board proposal");
          const target = yield* boundProject(thread.projectId);
          const result = yield* request(
            "projects/" + encodeURIComponent(target.slug) + "/graph/apply-proposal",
            {
              key: key([
                id,
                "apply-proposal",
                apply.proposal_key,
                apply.revision,
                apply.selected_indices,
              ]),
              proposal_key: apply.proposal_key,
              revision: apply.revision,
              selected_indices: apply.selected_indices,
            },
          );
          if (result.status >= 200 && result.status < 300) return result.data;
          const error = decodeEngineError(result.data);
          return yield* failure(
            Option.isSome(error)
              ? error.value.error
              : `Applying board proposal returned HTTP ${result.status}.`,
          );
        }
        const execute = input.action === "execute";
        const submits = execute || input.action === "submit";
        if (submits && thread.interactionMode === "plan") {
          return yield* failure("Switch out of plan mode before submitting to AutoLoop.");
        }
        const legacyPath = "intake/" + id;
        // A legacy submit with just a version still addresses the original thread-only draft.
        const message =
          input.action === "submit" && !input.source_message_id
            ? undefined
            : yield* activeUserMessage(thread);
        if (submits) {
          const access = yield* loadCaller();
          yield* assertBroadestAccess(access, "start an AutoLoop task");
          if (execute) {
            yield* assertLiveCaller(access);
            if (!message || !input.authorization || !message.text.includes(input.authorization)) {
              return yield* failure(
                "Execute requires authorization from the active human message.",
              );
            }
          }
        }

        const source = input.source_message_id ?? message?.id;
        const target =
          source || execute || (input.action === "draft" && !input.version)
            ? yield* boundProject(thread.projectId)
            : undefined;
        const requestId =
          source && target
            ? key([
                "t3-autoloop",
                scope.environmentId,
                target.slug,
                caller.threadId,
                MessageId.make(source),
              ])
            : id;
        const path = "intake/" + requestId;
        const linkResult = (data: unknown, extra: object = {}) => {
          const draft = Option.getOrUndefined(decodeDraft(data));
          const receipt = draft?.receipt;
          const raw = data as Record<string, unknown> | null;
          const rawReceipt = raw?.receipt as Record<string, unknown> | undefined;
          const members = rawReceipt?.members as ReadonlyArray<Record<string, unknown>> | undefined;
          return {
            ...raw,
            source_message_id: source,
            ...extra,
            ...(target &&
              receipt && {
                receipt: {
                  ...rawReceipt,
                  task_href: taskHref(target.slug, receipt.task_key),
                  ...(receipt.members && {
                    members: receipt.members.map((member, index) => ({
                      ...members?.[index],
                      task_href: taskHref(target.slug, member.task_key),
                    })),
                  }),
                },
              }),
          };
        };

        if (input.action === "read") {
          const result = yield* readRequirement(path);
          if (path === legacyPath) return result;
          if ((result as { state?: string } | null)?.state === "no_draft") {
            return input.source_message_id ? result : yield* readRequirement(legacyPath);
          }
          if (result && typeof result === "object" && "requirement" in result) {
            return { ...result, requirement: linkResult(result.requirement) };
          }
          return linkResult(result);
        }

        const send = (route: string, body: object, readPath = path) =>
          request(route, body).pipe(
            Effect.filterOrFail(
              (result) => result.status !== 200 || result.data !== null,
              () => failure("AutoLoop returned no response body."),
            ),
            Effect.catch((error) =>
              request(readPath).pipe(
                Effect.option,
                Effect.flatMap((result) =>
                  Option.isSome(result) && result.value.status === 200
                    ? Effect.succeed(result.value)
                    : Effect.fail(error),
                ),
              ),
            ),
          );

        if (input.action === "submit") {
          if (!input.version) return yield* failure("Read the current version before submitting.");
          const result = yield* request(path + "/confirm", {
            key: key([requestId, "confirm", input.version]),
            version: input.version,
          });
          if (result.status !== 200) return yield* failure(engineDetail(result));
          return source ? linkResult(result.data) : result.data;
        }

        if (execute && input.existing_tasks) {
          if (input.form)
            return yield* failure("Use existing_tasks alone for already tracked work.");
          if (!target) return yield* failure("Could not identify the current project.");
          const board = yield* request("projects/" + encodeURIComponent(target.slug) + "/board");
          const parsed = Option.getOrUndefined(Schema.decodeUnknownOption(boardShape)(board.data));
          if (board.status !== 200 || !parsed)
            return yield* failure("Could not read the project board.");
          const cards = parsed.columns.flatMap((column) => column.tasks);
          const tasks = [];
          for (const reference of new Set(input.existing_tasks)) {
            const card = cards.find(
              (item) => item.task_key === reference || item.task_number === reference,
            );
            if (!card)
              return yield* failure(`Task ${reference} is not on the current project board.`);
            tasks.push({ ...card, task_href: taskHref(target.slug, card.task_key) });
          }
          return { state: "existing_tasks", tasks, source_message_id: source };
        }

        const revise = (route: string, version: number, form: object) =>
          send(
            route + "/revise",
            {
              key: key([route.slice("intake/".length), "revise", version, form]),
              version,
              reason: "Updated from the T3 conversation",
              ...(execute && { execution_retry: true }),
              form,
            },
            route,
          );

        if (!execute && !source) {
          // Old clients can still create and revise the thread's legacy draft.
          if (!input.form || (!input.version && !input.deliverable)) {
            return yield* failure(
              "Provide the draft form and a concise deliverable for a new draft.",
            );
          }
          const result = input.version
            ? yield* revise(path, input.version, input.form)
            : yield* request("intake", {
                key: id,
                project: target?.slug,
                original_request: input.deliverable,
                form: input.form,
              });
          if (result.status !== 200) return yield* failure(engineDetail(result));
          return result.data;
        }

        let result = yield* request(path);
        if (
          result.status === 404 &&
          input.version &&
          !input.source_message_id &&
          !execute &&
          input.form
        ) {
          result = yield* revise(legacyPath, input.version, input.form);
          if (result.status !== 200) return yield* failure(engineDetail(result));
          return result.data;
        }
        if (result.status === 404) {
          if (input.source_message_id && input.source_message_id !== message?.id) {
            return yield* failure(
              "The earlier requirement was not found in this project and conversation.",
            );
          }
          if (input.version) return yield* failure("The requested draft version was not found.");
          if (!target || !input.form || (!message && !input.deliverable)) {
            return yield* failure("Provide a requirement form for the current project.");
          }
          const original = message?.text.trim();
          if (!original || original.length > 2500) {
            if (!input.deliverable)
              return yield* failure("Provide a concise deliverable for this request.");
          }
          const body = {
            key: requestId,
            project: target.slug,
            original_request: original && original.length <= 2500 ? original : input.deliverable,
            form: input.form,
          };
          result = yield* send("intake", body);
          if (result.status === 409 || result.status === 400) {
            const saved = yield* request(path);
            if (saved.status === 200) result = saved;
          }
        } else if (result.status === 200 && input.version && input.form) {
          const current = Option.getOrUndefined(decodeDraft(result.data));
          if (current && execute && current.receipt) return linkResult(result.data);
          if (
            current &&
            (current.current_version === input.version ||
              !isDeepStrictEqual(current.form, input.form))
          ) {
            const revision = yield* revise(path, input.version, input.form);
            if (
              execute &&
              revision.status === 400 &&
              Option.getOrUndefined(decodeEngineError(revision.data))?.code === "repreview_required"
            ) {
              return linkResult(result.data, {
                state: "revision_required",
                issue: engineDetail(revision),
              });
            }
            result = revision;
          }
        }
        if (result.status !== 200) return yield* failure(engineDetail(result));
        const draft = Option.getOrUndefined(decodeDraft(result.data));
        if (!draft) return yield* failure("AutoLoop returned an invalid requirement preview.");
        if (!execute || draft.receipt || !draft.plan.can_confirm) return linkResult(result.data);
        if (input.form && !isDeepStrictEqual(draft.form, input.form)) {
          return linkResult(result.data, {
            state: "revision_required",
            issue:
              "This request already has a different saved form. Use its current version to revise it.",
          });
        }
        const confirmation = yield* send(path + "/confirm", {
          key: key([requestId, "confirm", draft.current_version]),
          version: draft.current_version,
        });
        if (
          confirmation.status === 200 &&
          Option.getOrUndefined(decodeDraft(confirmation.data))?.receipt
        ) {
          return linkResult(confirmation.data);
        }
        return linkResult(result.data, {
          state:
            Option.getOrUndefined(decodeEngineError(confirmation.data))?.code ===
            "repreview_required"
              ? "revision_required"
              : "confirmation_pending",
          issue:
            confirmation.status === 200
              ? "No receipt yet. Retry execute for the same message and version."
              : engineDetail(confirmation),
        });
      }),
    ),
  } satisfies McpToolAccess.Handlers<typeof AutoLoopToolkit.tools>;
});

export const layer = McpToolAccess.toLayer(AutoLoopToolkit, make);
