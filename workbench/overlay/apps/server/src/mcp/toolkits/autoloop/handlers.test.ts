import { EnvironmentId, MessageId, ThreadId } from "@t3tools/contracts";
import { autoLoopConsultationThreadId } from "@t3tools/shared/autoLoopConsultation";
import { expect, it } from "@effect/vitest";
import * as Effect from "effect/Effect";
import * as FileSystem from "effect/FileSystem";
import { FetchHttpClient } from "effect/http";
import * as Layer from "effect/Layer";
import * as Schema from "effect/Schema";
import * as Stream from "effect/Stream";
import * as ServerEnvironment from "../../../environment/ServerEnvironment.ts";
import * as Orchestrator from "../../../orchestration-v2/Orchestrator.ts";
import * as Project from "../../../project/ProjectService.ts";
import * as McpInvocationContext from "../../McpInvocationContext.ts";
import * as McpToolAccess from "../../McpToolAccess.ts";
import { liveThreadShell, liveThreadsLayer } from "../../McpToolAccess.testkit.ts";
import { layer } from "./handlers.ts";
import { AutoLoopToolkit } from "./tools.ts";

const decodeDraftInput = Schema.decodeUnknownSync(
  Schema.Struct({ key: Schema.String, form: Schema.Unknown }),
);
const decodeRevisionInput = Schema.decodeUnknownSync(
  Schema.Struct({ version: Schema.Int, form: Schema.Unknown }),
);
const expectToolFailure = <E, R>(call: Effect.Effect<unknown, E, R>) =>
  call.pipe(
    Effect.matchEffect({
      onFailure: (error) => Effect.succeed(error),
      onSuccess: () => Effect.die("Expected the MCP tool to fail"),
    }),
  );

const setup = (threadId = ThreadId.make("shape-test")) =>
  Effect.gen(function* () {
    const thread = liveThreadShell(threadId);
    let planMode = false;
    let human: { id: MessageId; text: string } | undefined;
    let confirmationError: "baseline" | "lost" | undefined;
    const drafts = new Map<string, Record<string, unknown>>();
    const makeDraft = (draftKey: string, form: unknown, revision = 1) => {
      const needsRefinement =
        form !== null &&
        typeof form === "object" &&
        "acceptance" in form &&
        form.acceptance === "needs refinement";
      return {
        request_key: draftKey,
        preview_href: `/autoloop#/projects/fixture/draft/${draftKey}`,
        current_version: revision,
        form,
        plan: {
          can_confirm: !needsRefinement,
          issues: needsRefinement ? ["step: add evidence"] : [],
        },
        receipt: null,
      };
    };
    const dependencies = Layer.mergeAll(
      liveThreadsLayer,
      Layer.succeed(ServerEnvironment.ServerEnvironmentIdentity, {
        getEnvironmentId: Effect.succeed(EnvironmentId.make("persistent-runtime")),
      }),
      Layer.mock(Orchestrator.OrchestratorV2)({
        getThreadShell: () =>
          Effect.succeed(planMode ? { ...thread, interactionMode: "plan" } : thread),
        getThreadRecords: () =>
          Effect.succeed({
            runs: human ? [{ userMessageId: human.id }] : [],
          } as never),
        getMessagesById: () =>
          Effect.succeed(
            new Map(human ? [[human.id, { ...human, role: "user" as const } as never]] : []),
          ),
      }),
      Layer.mock(Project.ProjectService)({
        getById: () =>
          Effect.succeedSome({
            id: thread.projectId,
            title: "Shape fixture",
            workspaceRoot: "/workspace/fixture",
            defaultModelSelection: null,
            scripts: [],
            createdAt: "2026-01-01T00:00:00.000Z",
            updatedAt: "2026-01-01T00:00:00.000Z",
            deletedAt: null,
          }),
      }),
      FileSystem.layerNoop({ realPath: () => Effect.succeed("/workspace/fixture") }),
    );
    const toolkit = yield* AutoLoopToolkit.pipe(
      Effect.provide(McpToolAccess.HandlersLayer.layer(layer).pipe(Layer.provide(dependencies))),
    );
    const requests: Array<{ path: string; body: unknown }> = [];
    const receipt = { task_key: "a".repeat(64) };
    const execution = { task: { status_label: "遇到阻碍" } };
    const fetchEngine: typeof fetch = async (url, init) => {
      const path = new URL(String(url)).pathname;
      const body = init?.body == null ? null : await new Response(init.body).json();
      requests.push({ path, body });
      if (path === "/api/projects")
        return Response.json({ projects: [{ slug: "fixture", repo_path: "/workspace/fixture" }] });
      if (path === "/api/projects/fixture/board")
        return Response.json({
          columns: [{ tasks: [{ task_key: "card-one", task_number: "FIX-001" }] }],
        });
      if (path === "/api/projects/fixture/planning-context")
        return Response.json({ graph: { links: [], nodes: {} }, registered_checks: [] });
      if (path === "/api/projects/fixture/preflight") return Response.json({ paused: false });
      if (path === "/api/projects/fixture/start")
        return Response.json({
          scope: body && typeof body === "object" && "task" in body ? "task" : "project",
          cards: [],
        });
      if (path === "/api/projects/fixture/tasks/card-one/stop")
        return Response.json({ accepted: true });
      if (path === "/api/projects/fixture/backlog")
        return Response.json({
          cards: [
            { task_key: "card-one", task_number: "FIX-001" },
            { task_key: "card-two", task_number: "FIX-002" },
            { task_key: "card-three", task_number: "FIX-003" },
          ],
        });
      if (path === "/api/tasks/card-one") return Response.json({ version: 1 });
      if (path === "/api/tasks/card-one/update") return Response.json({ version: 2 });
      if (human && path.startsWith("/api/intake") && !path.endsWith("board-proposal")) {
        const [draftKey, action] = path.slice("/api/intake/".length).split("/");
        if (path === "/api/intake") {
          const { key, form } = decodeDraftInput(body);
          const draft = makeDraft(key, form);
          drafts.set(key, draft);
          return Response.json(draft);
        }
        const draft = draftKey && drafts.get(draftKey);
        if (!draft) return Response.json(null, { status: 404 });
        if (action === "revise") {
          const { form, version } = decodeRevisionInput(body);
          if (
            typeof form === "object" &&
            form !== null &&
            "acceptance" in form &&
            form.acceptance === "dropped original result"
          ) {
            return Response.json(
              { error: "Retain hosted-reissue-regression", code: "repreview_required" },
              { status: 400 },
            );
          }
          const revision = makeDraft(draftKey, form, version + 1);
          drafts.set(draftKey, revision);
          return Response.json(revision);
        }
        if (action === "confirm") {
          if (confirmationError === "baseline") {
            confirmationError = undefined;
            return Response.json(
              { error: "Re-preview the changed baseline", code: "repreview_required" },
              { status: 400 },
            );
          }
          draft.receipt = { ...receipt, members: [{ ...receipt, group: "物流订单协作" }] };
          if (confirmationError === "lost") {
            confirmationError = undefined;
            throw new Error("connection closed after response was committed");
          }
        }
        return Response.json(draft);
      }
      if (path === "/api/intake") return Response.json({ current_version: 1, receipt: null });
      if (path === "/api/intake/board-proposal")
        return Response.json({
          preview_href: `/autoloop#/projects/fixture/proposal/${"b".repeat(64)}`,
        });
      if (path === "/api/projects/fixture/graph/apply-proposal")
        return Response.json({
          revision: "next-graph-revision",
          applied: [
            { index: 0, op: "reopen_task" },
            { index: 1, op: "remove_edge" },
          ],
        });
      if (path === "/api/tasks/" + receipt.task_key) return Response.json(execution);
      if (path.endsWith("/revise")) return Response.json({ current_version: 2, receipt: null });
      if (path.endsWith("/confirm") || requests.length > 1)
        return Response.json({ current_version: 2, receipt });
      return Response.json(null, { status: 404 });
    };
    const invoke = (
      name: keyof typeof toolkit.tools,
      input: Parameters<typeof toolkit.handle>[1],
    ) =>
      toolkit.handle(name, input).pipe(
        Stream.unwrap,
        Stream.runCollect,
        Effect.map((results) => results.at(-1)?.result),
        Effect.provideService(FetchHttpClient.Fetch, fetchEngine),
        Effect.provideService(McpInvocationContext.McpInvocationContext, {
          environmentId: EnvironmentId.make("shape-test"),
          requestNamespace: "shape-test",
          thread: {
            threadId: thread.id,
            providerInstanceId: thread.providerInstanceId,
            providerSessionId: "shape-test",
          },
          client: undefined,
          capabilities: new Set(["orchestration"] as const),
          issuedAt: 1,
        }),
        Effect.provide(dependencies),
      );
    return {
      call: (input: Parameters<typeof invoke>[1]) => invoke("autoloop_requirement", input),
      cards: (input: Parameters<typeof invoke>[1]) => invoke("autoloop_tasks", input),
      execution,
      receipt,
      requests,
      setMessage: (id: string, text: string) => {
        human = { id: MessageId.make(id), text };
      },
      failConfirmationOnce: (kind: typeof confirmationError) => {
        confirmationError = kind;
      },
      setPlanMode: (value: boolean) => {
        planMode = value;
      },
    };
  });

it.effect(
  "allows live card reads but refuses development even outside plan mode in a task consultation",
  () =>
    Effect.gen(function* () {
      const { call, cards, requests, setMessage } = yield* setup(
        autoLoopConsultationThreadId("card-one"),
      );
      setMessage("consultation-question", "请修复这个问题");
      expect(yield* cards({ action: "read", task: "card-one" })).toEqual({ version: 1 });
      const readCount = requests.length;
      for (const action of [
        "create",
        "update",
        "start",
        "pause",
        "preflight",
        "observe",
        "check",
        "handoff",
      ] as const) {
        const result = yield* expectToolFailure(cards({ action }));
        expect(result).toEqual(
          expect.objectContaining({ message: expect.stringContaining("can only read AutoLoop") }),
        );
      }
      for (const action of ["draft", "execute", "submit", "propose", "apply_proposal"] as const) {
        const result = yield* expectToolFailure(call({ action }));
        expect(result).toEqual(
          expect.objectContaining({ message: expect.stringContaining("can only read AutoLoop") }),
        );
      }
      expect(requests).toHaveLength(readCount);
    }),
);

it.effect(
  "saves a mixed board proposal from plan mode and returns its preview without dispatch",
  () =>
    Effect.gen(function* () {
      const { call, requests, setPlanMode } = yield* setup();
      setPlanMode(true);
      const proposal = {
        revision: "graph-revision",
        report: "先整理现有卡片，再补上缺失验收。",
        actions: [
          { op: "set_group", task: "FIX-001", group: "发布验收", reason: "归到发布流程" },
          { op: "add_edge", from: "FIX-001", to: "FIX-002", reason: "先核对再发布" },
          { op: "archive_task", task: "FIX-003", reason: "旧路径已经下线" },
          { op: "reopen_task", task: "FIX-004", reason: "还有回归未完成" },
          { op: "set_lane", task: "FIX-004", lane: "run_queue", reason: "本期补做回归" },
          {
            op: "create_task",
            title: "补齐入口验收",
            description: "回读部署后的入口状态。",
            group: "发布验收",
            lane: "run_queue",
            write_scope: ["src/entry.ts"],
            acceptance: [
              {
                id: "entry",
                method: "inspect",
                target: "src/entry.ts",
                operator: "exists",
                expected: true,
              },
            ],
            reason: "当前看板缺少入口验收",
          },
          {
            op: "create_task",
            title: "等待外部审批",
            description: "负责人回填审批回执。",
            group: "发布验收",
            lane: "external_wait",
            reason: "外部审批完成后再发布",
          },
          {
            op: "create_task",
            title: "归档旧发布记录",
            description: "下期回看历史记录的归档范围。",
            group: "发布验收",
            lane: "roadmap",
            write_scope: [],
            acceptance: [],
            reason: "归档排在下一期",
          },
        ],
      } as const;
      const receipt = yield* call({ action: "propose", proposal });
      expect(receipt).toMatchObject({
        preview_href: `/autoloop#/projects/fixture/proposal/${"b".repeat(64)}`,
      });
      expect(requests.map(({ path }) => path)).toEqual([
        "/api/projects",
        "/api/intake/board-proposal",
      ]);
      expect(requests[1]?.body).toEqual({
        ...proposal,
        project: "fixture",
        key: expect.any(String),
      });
      expect(yield* call({ action: "propose", proposal })).toEqual(receipt);
      expect(requests[3]?.body).toEqual(requests[1]?.body);
      const apply = {
        action: "apply_proposal",
        apply_proposal: {
          proposal_key: "b".repeat(64),
          revision: "graph-revision",
          selected_indices: [0, 1],
        },
      } as const;
      const denied = yield* call(apply).pipe(
        Effect.match({ onFailure: (error) => error, onSuccess: () => null }),
      );
      expect(denied).toMatchObject({
        message: "Switch out of plan mode before applying a board proposal.",
      });
      setPlanMode(false);
      const applied = yield* call(apply);
      expect(applied).toEqual({
        revision: "next-graph-revision",
        applied: [
          { index: 0, op: "reopen_task" },
          { index: 1, op: "remove_edge" },
        ],
      });
      expect(yield* call(apply)).toEqual(applied);
      const applyRequests = requests.filter(
        ({ path }) => path === "/api/projects/fixture/graph/apply-proposal",
      );
      expect(applyRequests).toHaveLength(2);
      expect(applyRequests[0]?.body).toEqual({
        key: expect.any(String),
        proposal_key: "b".repeat(64),
        revision: "graph-revision",
        selected_indices: [0, 1],
      });
      expect(applyRequests[1]?.body).toEqual(applyRequests[0]?.body);
    }),
);

it.effect("forwards lanes, write scope and correction references when creating cards", () =>
  Effect.gen(function* () {
    const { cards, requests } = yield* setup();
    const availabilityTarget = {
      environment: "formal_workbench",
      entrypoint: "http://127.0.0.1:8770/autoloop",
    };
    const originalPublicKey = "b".repeat(64);
    const create = {
      action: "create",
      cards: [
        { key: "one", title: "核对任务", lane: "external_wait" },
        {
          key: "two",
          title: "发布工作台",
          description: "核对工作台页面已更新。",
          group: "工作台验收",
          lane: "run_queue",
          write_scope: ["src/entry.ts"],
          acceptance: [
            {
              id: "entry",
              method: "inspect",
              target: "src/entry.ts",
              operator: "exists",
              expected: true,
            },
          ],
          correction_of: "FIX-010",
          availability_target: availabilityTarget,
          after: ["one"],
        },
        { key: "three", title: "补正交付", correction_of: originalPublicKey },
      ],
    } as const;
    const created = yield* cards(create);
    expect(created).toMatchObject({
      cards: [{ task_number: "FIX-001" }, { task_number: "FIX-002" }, { task_number: "FIX-003" }],
    });
    expect(yield* cards(create)).toEqual(created);
    const backlog = requests.filter(({ path }) => path === "/api/projects/fixture/backlog");
    expect(backlog).toHaveLength(2);
    expect(backlog[0]?.body).toEqual({
      cards: [
        { ...create.cards[0], key: "681dab4630442b37d83498e01d209525", after: [] },
        {
          ...create.cards[1],
          key: "0b7d8eeb7c73db423f6de18066e427d1",
          after: ["681dab4630442b37d83498e01d209525"],
        },
        {
          key: "26043987627801b8805f2c60c44304e4",
          title: "补正交付",
          correction_of: originalPublicKey,
          after: [],
        },
      ],
    });
    expect(backlog[1]?.body).toEqual(backlog[0]?.body);
  }),
);

it.effect("reads, revises and retries confirmation against the same thread requirement", () =>
  Effect.gen(function* () {
    const { call, cards, execution, receipt, requests, setPlanMode } = yield* setup();
    expect(yield* cards({ action: "list" })).toMatchObject({
      columns: [{ tasks: [{ task_number: "FIX-001" }] }],
    });
    expect(yield* cards({ action: "read", task: "FIX-001" })).toEqual({ version: 1 });
    expect(
      yield* cards({
        action: "update",
        task: "FIX-001",
        version: 1,
        changes: { priority: 2, group: "待验收" },
      }),
    ).toEqual({ version: 2 });
    expect(yield* cards({ action: "preflight" })).toEqual({ paused: false });
    expect(
      yield* cards({ action: "start", agent: "auto", task: "FIX-001", request_key: "one" }),
    ).toMatchObject({ scope: "task" });
    expect(yield* cards({ action: "start", agent: "auto", request_key: "batch" })).toMatchObject({
      scope: "project",
    });
    expect(yield* cards({ action: "stop", task: "FIX-001", request_key: "stop" })).toEqual({
      accepted: true,
    });
    expect(yield* call({ action: "project_context" })).toEqual({
      graph: { links: [], nodes: {} },
      registered_checks: [],
    });
    expect(requests.find(({ path }) => path.endsWith("/update"))?.body).toEqual({
      version: 1,
      changes: { priority: 2, group: "待验收" },
    });
    requests.length = 0;
    expect(yield* call({ action: "read" })).toEqual({ state: "no_draft" });
    expect(
      yield* call({
        action: "draft",
        deliverable: "Add CSV export",
        form: { environment: "preview", acceptance: "Report downloads as CSV", parallel: false },
      }),
    ).toEqual({ current_version: 1, receipt: null });
    expect(
      yield* call({
        action: "draft",
        version: 1,
        form: { environment: "preview", acceptance: "Report downloads as CSV", parallel: false },
      }),
    ).toEqual({ current_version: 2, receipt: null });
    const submit = { action: "submit", version: 2 } as const;
    setPlanMode(true);
    const denied = yield* call(submit).pipe(
      Effect.match({ onFailure: (error) => error, onSuccess: () => null }),
    );
    expect(denied).toMatchObject({
      message: "Switch out of plan mode before submitting to AutoLoop.",
    });
    setPlanMode(false);
    expect(yield* call(submit)).toEqual({ current_version: 2, receipt });
    expect(yield* call(submit)).toEqual({ current_version: 2, receipt });
    expect(yield* call({ action: "read" })).toEqual({
      requirement: { current_version: 2, receipt },
      execution,
    });
    const root = requests[0]?.path;
    expect(root).toMatch(/^\/api\/intake\/[0-9a-f]{32}$/);
    expect(requests.map(({ path }) => path)).toEqual([
      root,
      "/api/projects",
      "/api/intake",
      root + "/revise",
      root + "/confirm",
      root + "/confirm",
      root,
      "/api/tasks/" + receipt.task_key,
    ]);
    expect(requests[2]?.body).toMatchObject({
      key: root?.split("/").at(-1),
      project: "fixture",
      original_request: "Add CSV export",
    });
    expect(requests[4]?.body).toEqual(requests[5]?.body);
  }),
);

const authorizesLogistics = "修复企微对话入口、待发送订单重发和托管签约撤销";
const logisticsForm = {
  environment: "物流工作台",
  acceptance: "包含：当前状态",
  parallel: true,
  group: "物流订单协作",
  steps: ["企微会话", "订单重发", "托管撤销"].map((title, index) => ({
    id: `logistics-${index}`,
    title,
    focus: "implementation",
    lane: "run_queue",
    paths: [`src/logistics-${index}.ts`],
    output: title,
    intent: "change_behavior",
    checks: [
      {
        id: `project-check-${index}`,
        method: "command",
        argv: [
          "/usr/bin/env",
          "PYTHONPATH=src",
          "./tools/order-audit",
          "--new-policy",
          "bulk and private",
          `tests/candidate-${index}.ts`,
        ],
        operator: "exit_code",
        expected: 0,
      },
    ],
  })),
};

it.effect("redirects the old three-card create shape before any card is written", () =>
  Effect.gen(function* () {
    const { cards, requests } = yield* setup();
    const candidateCards = logisticsForm.steps.map(({ id, title, paths }) => ({
      key: id,
      title,
      description: `复现并修复${title}`,
      lane: "run_queue",
      deliverable: "code",
      intent: "change_behavior",
      mode: "implementation",
      focus: "implementation",
      write_scope: paths,
      acceptance: [
        { id, method: "command", argv: ["/usr/bin/true"], operator: "exit_code", expected: 0 },
      ],
    }));
    expect(yield* cards({ action: "create", cards: candidateCards })).toMatchObject({
      state: "plan_required",
      next: { tool: "autoloop_requirement", action: "project_context" },
      candidate_cards: candidateCards,
    });
    expect(requests.map(({ path }) => path)).toEqual(["/api/projects"]);
    expect(
      yield* cards({
        action: "create",
        manual_backlog: true,
        cards: candidateCards.map(({ lane: _lane, ...card }) => card),
      }),
    ).toMatchObject({
      cards: [{ task_number: "FIX-001" }, { task_number: "FIX-002" }, { task_number: "FIX-003" }],
    });
  }),
);

it.effect(
  "uses the originating message for exactly one confirmation and a distinct second request",
  () =>
    Effect.gen(function* () {
      const { call, requests, setMessage, failConfirmationOnce } = yield* setup();
      setMessage("human-first", authorizesLogistics);
      failConfirmationOnce("lost");
      const input = {
        action: "execute",
        authorization: authorizesLogistics,
        form: logisticsForm,
      } as const;
      const first = yield* call(input);
      expect(first).toMatchObject({
        source_message_id: "human-first",
        receipt: {
          task_href: `/autoloop#/projects/fixture/${"a".repeat(64)}`,
          members: [
            { group: "物流订单协作", task_href: `/autoloop#/projects/fixture/${"a".repeat(64)}` },
          ],
        },
      });
      expect(yield* call(input)).toEqual(first);
      setMessage("human-second", "再执行一个独立需求。");
      expect(yield* call({ ...input, authorization: "再执行一个独立需求。" })).toMatchObject({
        source_message_id: "human-second",
        receipt: { task_key: "a".repeat(64) },
      });
      expect(yield* call({ action: "read", source_message_id: "human-first" })).toMatchObject({
        requirement: first,
      });
      const submits = requests.filter(({ path }) => path === "/api/intake");
      expect(submits.map(({ body }) => body)).toMatchObject([
        { original_request: authorizesLogistics, form: logisticsForm },
        { original_request: "再执行一个独立需求。" },
      ]);
      const confirms = requests.filter(({ path }) => path.endsWith("/confirm"));
      expect(confirms).toHaveLength(2);
      expect(confirms[0]?.path).not.toBe(confirms[1]?.path);
      expect(requests.some(({ path }) => /\/(start|backlog)$/.test(path))).toBe(false);
    }),
);

it.effect("keeps analysis read-only and a plan unconfirmed, then revises before execution", () =>
  Effect.gen(function* () {
    const { call, setMessage, setPlanMode, failConfirmationOnce, requests } = yield* setup();
    setMessage("human-analysis", "分析一下，先暂停，不要执行。");
    yield* call({ action: "project_context" });
    const falseAuthorization = yield* expectToolFailure(
      call({ action: "execute", authorization: authorizesLogistics, form: logisticsForm }),
    );
    expect(falseAuthorization.message).toContain("active human message");
    expect(requests.every(({ body }) => body === null)).toBe(true);

    setPlanMode(true);
    setMessage("human-plan", "只给我一份计划。");
    yield* call({ action: "draft", form: { ...logisticsForm, acceptance: "needs refinement" } });
    expect(requests.some(({ path }) => path.endsWith("/confirm"))).toBe(false);
    expect(
      yield* expectToolFailure(
        call({ action: "execute", authorization: "只给我一份计划。", form: logisticsForm }),
      ),
    ).toMatchObject({ message: expect.stringContaining("plan mode") });

    setPlanMode(false);
    setMessage("human-approve", "现在执行这份计划。");
    failConfirmationOnce("baseline");
    const execute = {
      action: "execute",
      source_message_id: "human-plan",
      authorization: "现在执行这份计划。",
      form: logisticsForm,
    } as const;
    expect(
      yield* call({
        action: execute.action,
        source_message_id: execute.source_message_id,
        authorization: execute.authorization,
      }),
    ).toMatchObject({
      receipt: null,
      plan: { issues: ["step: add evidence"] },
    });
    expect(
      yield* call({
        ...execute,
        version: 1,
        form: { ...logisticsForm, acceptance: "dropped original result" },
      }),
    ).toMatchObject({
      current_version: 1,
      form: { acceptance: "needs refinement" },
      state: "revision_required",
      issue: "Retain hosted-reissue-regression",
    });
    expect(yield* call({ ...execute, version: 1 })).toMatchObject({
      current_version: 2,
      state: "revision_required",
      issue: "Re-preview the changed baseline",
    });
    expect(yield* call({ ...execute, version: 2 })).toMatchObject({
      current_version: 3,
      receipt: { task_key: "a".repeat(64) },
    });
    expect(
      requests.filter(({ path }) => path.endsWith("/revise")).map(({ body }) => body),
    ).toMatchObject([
      { execution_retry: true },
      { execution_retry: true },
      { execution_retry: true },
    ]);
    expect(requests.filter(({ path }) => path === "/api/intake")).toHaveLength(1);
  }),
);

it.effect("returns existing card links only from the bound project without starting copies", () =>
  Effect.gen(function* () {
    const { call, requests, setMessage } = yield* setup();
    const authorization = "请继续处理 FIX-001。";
    setMessage("human-existing", authorization);
    expect(
      yield* call({ action: "execute", authorization, existing_tasks: ["FIX-001"] }),
    ).toMatchObject({
      state: "existing_tasks",
      tasks: [{ task_number: "FIX-001", task_href: "/autoloop#/projects/fixture/card-one" }],
    });
    expect(requests.every(({ body }) => body === null)).toBe(true);
  }),
);
