import {
  McpCapabilityUnavailableError,
  OrchestratorMcpFailure,
  TrimmedNonEmptyString,
} from "@t3tools/contracts";
import * as FileSystem from "effect/FileSystem";
import * as Schema from "effect/Schema";
import { McpSchema } from "effect/ai";
import * as Tool from "effect/ai/Tool";
import * as Toolkit from "effect/ai/Toolkit";
import * as Orchestrator from "../../../orchestration-v2/Orchestrator.ts";
import * as ThreadManagement from "../../../orchestration-v2/ThreadManagementService.ts";
import * as Project from "../../../project/ProjectService.ts";
import * as McpInvocationContext from "../../McpInvocationContext.ts";

const line = (limit: number) => TrimmedNonEmptyString.check(Schema.isMaxLength(limit));
const observation = Schema.Struct({
  id: line(128),
  method: Schema.Literals(["browser", "computer", "readback"]),
  target: Schema.String,
  field: Schema.String,
  operator: Schema.Literals(["equals", "contains"]),
  expected: Schema.Union([Schema.String, Schema.Int, Schema.Boolean]),
});
const criterion = Schema.Struct({
  id: line(128),
  method: Schema.Literals(["command", "inspect", "manual"]),
  target: Schema.optional(Schema.String),
  argv: Schema.optional(Schema.Array(Schema.String)),
  operator: Schema.Literals(["equals", "contains", "exit_code", "exists"]),
  expected: Schema.Union([Schema.String, Schema.Int, Schema.Boolean]),
});
const intent = Schema.Literals(["change_behavior", "verify", "artifact"]);
const dependency = Schema.Struct({
  task: line(150),
  reason: line(350),
  input: Schema.optional(Schema.Literals(["delivery", "behavior"])),
});
const taskLane = Schema.Literals(["run_queue", "external_wait", "roadmap"]);
const focus = Schema.Literals(["interface", "implementation", "unit", "live", "docs", "decision"]);
const stepId = line(64).check(Schema.isPattern(/^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/));
const planStep = Schema.Struct({
  id: Schema.optional(stepId),
  group: Schema.optional(line(100)),
  lane: Schema.optional(taskLane),
  title: line(150),
  focus,
  business_choice: Schema.optional(
    Schema.Struct({
      question: line(300),
      impact: line(500),
      options: Schema.Array(Schema.Struct({ value: line(150), label: line(150) })),
      recommended: line(150),
    }),
  ),
  paths: Schema.Array(line(300)).check(Schema.isMaxLength(5)),
  output: line(600),
  intent,
  verification_profile: Schema.optional(line(64)),
  after: Schema.optional(
    Schema.Array(
      Schema.Union([
        dependency.mapFields((fields) => ({
          ...fields,
          consumes: Schema.optional(line(350)),
        })),
        Schema.Struct({
          step_id: stepId,
          reason: line(350),
          input: Schema.optional(Schema.Literals(["delivery", "behavior"])),
          consumes: Schema.optional(line(350)),
        }),
      ]),
    ).check(Schema.isMaxLength(15)),
  ),
  checks: Schema.optional(Schema.Array(criterion)),
  observations: Schema.optional(Schema.Array(observation)),
});
const version = Schema.Int.check(Schema.isGreaterThan(0));
const parkedLane = Schema.Literals(["external_wait", "roadmap"]);
const proposalTask = {
  op: Schema.Literal("create_task"),
  title: line(600),
  description: line(12000),
  group: line(150),
  reason: line(500),
};
const boardProposalAction = Schema.Union([
  Schema.Struct({
    op: Schema.Literal("set_group"),
    task: line(150),
    group: Schema.NullOr(line(150)),
    reason: line(500),
  }),
  Schema.Struct({
    op: Schema.Literals(["add_edge", "add_dep", "remove_edge", "remove_dep"]),
    from: line(150),
    to: line(150),
    input: Schema.optional(Schema.Literals(["delivery", "behavior"])),
    reason: line(350),
  }),
  Schema.Struct({
    op: Schema.Literals(["archive_task", "archive", "reopen_task", "reopen"]),
    task: line(150),
    reason: line(500),
  }),
  Schema.Struct({
    op: Schema.Literal("set_lane"),
    task: line(150),
    lane: taskLane,
    reason: line(500),
  }),
  Schema.Struct({
    ...proposalTask,
    lane: Schema.optional(Schema.Literal("run_queue")),
    write_scope: Schema.Array(line(300)).check(Schema.isMinLength(1)),
    acceptance: Schema.Array(criterion).check(Schema.isMinLength(1)),
  }),
  Schema.Struct({
    ...proposalTask,
    lane: parkedLane,
    write_scope: Schema.optional(Schema.Array(line(300))),
    acceptance: Schema.optional(Schema.Array(criterion)),
  }),
]);

export const AutoLoopToolkit = Toolkit.make(
  Tool.make("autoloop_tasks", {
    description:
      "Manage real task cards on the current project's AutoLoop board. List or read by task number/key. Create cards without starting them. For new development work to execute, use autoloop_requirement execute. When the user asks for multiple manual Backlog cards only, use manual_backlog. The default is Backlog. Use lane run_queue for Todo with write_scope and executable acceptance, external_wait for a manual gate, or roadmap for deferred work. " +
      "For a correction, set the card's correction_of to the original task number or public key in the current project. " +
      "When delivery requires availability at a specific destination, set the card's optional availability_target with its environment (for example, formal_workbench) and the user's actual entrypoint. Supply stable card keys per conversation and reuse exactly on retry. after refers to earlier keys in this batch. For update, read first and supply its version. Call agents for configured profiles and preflight to see the baseline and blockers. Start with agent auto for model routing. Mark test-only work as regression and exact file imports as import, with sources mapping relative paths to full Git commits. Pause and resume stop or restart project pick-up while in-flight work continues. With explicit user authorization call start, using one task number for a single card or omitting it for project pick-up. Supply an idempotency request_key. A task start queues the selected card; a project start activates automatic pick-up from the runway. Read execution fields for plan issues and actual run IDs. Return actual card numbers. For browser, computer and record readback, observations declare the target, observed field and expected value. Inside the bound task thread use action observe with its observation id to capture a host receipt. From the main AutoLoop task conversation, call action check by itself to run its project acceptance commands or read a passing receipt for the same candidate. " +
      "From that same conversation, use action handoff only after committing the candidate and actually passing the required checks on it. Supply a concise summary of the delivery and check results. After the host accepts the handoff, stop editing and testing and write your final reply. If check is still running, call check again to read the same result. If check or handoff is unavailable, finish normally with the committed candidate and the host's result so the workspace delivery can continue from the original card.",
    parameters: Schema.Struct({
      action: Schema.Literals([
        "list",
        "read",
        "create",
        "update",
        "agents",
        "preflight",
        "start",
        "pause",
        "resume",
        "stop",
        "observe",
        "check",
        "handoff",
      ]),
      task: Schema.optional(line(128)),
      observation: Schema.optional(line(128)),
      summary: Schema.optional(TrimmedNonEmptyString),
      agent: Schema.optional(line(100)),
      request_key: Schema.optional(line(100)),
      version: Schema.optional(version),
      manual_backlog: Schema.optional(Schema.Boolean),
      cards: Schema.optional(
        Schema.Array(
          Schema.Struct({
            key: line(100),
            title: line(600),
            group: Schema.optional(line(100)),
            correction_of: Schema.optional(Schema.String),
            description: Schema.optional(Schema.String),
            lane: Schema.optional(taskLane),
            write_scope: Schema.optional(Schema.Array(line(300))),
            intent: Schema.optional(intent),
            verification_profile: Schema.optional(line(64)),
            mode: Schema.optional(Schema.Literals(["implementation", "import", "regression"])),
            sources: Schema.optional(Schema.Record(Schema.String, Schema.String)),
            deliverable: Schema.optional(
              Schema.Literals(["text", "file", "code", "browser", "computer", "readback"]),
            ),
            availability_target: Schema.optional(
              Schema.Struct({
                environment: line(100),
                entrypoint: line(1000),
              }),
            ),
            acceptance: Schema.optional(Schema.Array(criterion)),
            observations: Schema.optional(Schema.Array(observation)),
            after: Schema.optional(Schema.Array(line(100))),
            requires: Schema.optional(Schema.Array(dependency)),
            focus: Schema.optional(focus),
          }),
        ),
      ),
      changes: Schema.optional(
        Schema.Struct({
          title: Schema.optional(line(600)),
          description: Schema.optional(Schema.String),
          priority: Schema.optional(Schema.Int),
          group: Schema.optional(Schema.NullOr(line(100))),
          due_date: Schema.optional(Schema.NullOr(Schema.String)),
          state: Schema.optional(Schema.Literals(["Inbox", "Todo", "Backlog"])),
        }),
      ),
    }),
    success: Schema.Unknown,
    failure: Schema.Union([OrchestratorMcpFailure, McpCapabilityUnavailableError]),
    dependencies: [
      McpInvocationContext.McpInvocationContext,
      Orchestrator.OrchestratorV2,
      Project.ProjectService,
      ThreadManagement.ThreadManagementService,
      FileSystem.FileSystem,
    ],
  })
    .annotate(Tool.Title, "Manage AutoLoop task cards")
    .annotate(McpSchema.EnabledWhen, McpInvocationContext.hiddenFromOutsideClients),
  Tool.make("autoloop_requirement", {
    description:
      "Plan and hand off development in the current AutoLoop project. Start with project_context and inspect relevant files, current cards and accepted checks. " +
      "For questions and analysis, use read-only actions. For a plan without execution, use draft. When the current user asks to fix or deliver the work through AutoLoop, use execute with the form and a verbatim excerpt of the current user's authorization. This saves, validates and confirms the plan in one tool call. " +
      "Use source_message_id from the tool response when continuing an earlier request, and omit it for a new request. Use existing_tasks when the whole request is already tracked; for missing work, define only new steps and reference an existing task in after only when its output is consumed. " +
      "In form.steps use id, title, focus (implementation for normal fixes), paths (up to five relative files or directories), output, intent (change_behavior for fixes), checks, and optional group, lane and after. Preserve exact project command argv, including new tools, parameters, environment assignments and test selectors. Existing checks are examples. Project commands require no registration. Concrete repository inspections are also supported. For after, provide reason and consumes, with step_id for an internal dependency or task for an existing project card. " +
      "A board proposal can combine grouping, dependencies, archiving, reopening, and new task drafts. Use set_lane to change a card's lane. For create_task, use lane run_queue with write_scope and executable acceptance, external_wait for a manual gate, or roadmap for deferred work. Return preview_href for the user to select and apply changes in the workbench. Saving this proposal does not change the board or start execution. " +
      "When the user has explicitly confirmed applying a saved board proposal in chat (for example reopening a task, removing/adding dependencies, or archiving), use apply_proposal with proposal_key, revision, and selected_indices to apply it directly without asking them to click in the workbench. " +
      "Read the current draft first. Use the user's latest corrections and put changes to the original scope in form.clarification. Distinguish assumptions from " +
      "requirements. Use known representative inputs, such as the existing file and exact text to check. " +
      "Inspect plan.issues, plan.warnings and plan.execution_preview after saving. Use returned node, assertion and edge IDs to revise the specific issue. Warnings and scope or capacity waits may remain after the plan can be confirmed. " +
      "Use submit for previously saved legacy drafts only after the user authorizes execution. For execute, fix returned technical issues and retry with the current version. " +
      "/shape by itself never authorizes execution. A submit receipt means the task was queued. " +
      "Return its task_href and member links. A receipt records scheduling, not completion. For progress requests use read and report execution.task.status_label if available. " +
      "Do not claim completion or perform the work yourself after handing it to AutoLoop.",
    parameters: Schema.Struct({
      action: Schema.Literals([
        "read",
        "project_context",
        "draft",
        "execute",
        "submit",
        "propose",
        "apply_proposal",
      ]),
      source_message_id: Schema.optional(line(128)).annotate({
        description:
          "Origin returned by an earlier requirement in this thread. Omit for a new request.",
      }),
      authorization: Schema.optional(line(2500)).annotate({
        description:
          "For execute, quote the current human instruction that asks for execution verbatim.",
      }),
      existing_tasks: Schema.optional(
        Schema.Array(line(128)).check(Schema.isMinLength(1), Schema.isMaxLength(10)),
      ),
      proposal: Schema.optional(
        Schema.Struct({
          revision: line(100),
          report: Schema.optional(line(16000)),
          actions: Schema.Array(boardProposalAction).check(
            Schema.isMinLength(1),
            Schema.isMaxLength(200),
          ),
        }),
      ),
      apply_proposal: Schema.optional(
        Schema.Struct({
          proposal_key: line(100),
          revision: line(100),
          selected_indices: Schema.Array(Schema.Int.check(Schema.isGreaterThanOrEqualTo(0))).check(
            Schema.isMinLength(1),
            Schema.isMaxLength(200),
          ),
        }),
      ),
      version: Schema.optional(
        version.annotate({
          description: "Current version for updating a draft or submitting it.",
        }),
      ),
      deliverable: Schema.optional(
        line(2500).annotate({
          description:
            "One concise, standalone sentence describing the requested change. Write it as a task title. The original conversation is already stored in T3. Exclude chat commands, review requests, and instructions about when to submit.",
        }),
      ),
      form: Schema.optional(
        Schema.Struct({
          environment: line(300),
          acceptance: line(1800),
          parallel: Schema.Boolean,
          group: Schema.optional(line(100)),
          write_scope: Schema.optional(
            Schema.Array(line(512)).check(Schema.isMinLength(1), Schema.isMaxLength(40)),
          ),
          entry: Schema.optional(line(400)),
          example: Schema.optional(
            line(600).annotate({
              description:
                "A representative input or concrete starting state to use for verification.",
            }),
          ),
          result: Schema.optional(line(800)),
          preserve: Schema.optional(line(800)),
          tolerance: Schema.optional(line(500)),
          clarification: Schema.optional(line(2500)),
          architecture: Schema.optional(line(1800)),
          steps: Schema.optional(
            Schema.Array(planStep).check(Schema.isMinLength(1), Schema.isMaxLength(10)),
          ),
          checks: Schema.optional(Schema.Array(criterion)),
          acceptance_mappings: Schema.optional(
            Schema.Array(
              Schema.Union([
                Schema.Struct({
                  parent_criterion_id: line(64),
                  layer: Schema.Literal("parent_integration"),
                }),
                Schema.Struct({
                  parent_criterion_id: line(64),
                  layer: Schema.Literal("subtask"),
                  task: line(64),
                }),
              ]),
            ),
          ),
          observations: Schema.optional(Schema.Array(observation)),
        }),
      ),
    }),
    success: Schema.Unknown,
    failure: Schema.Union([OrchestratorMcpFailure, McpCapabilityUnavailableError]),
    dependencies: [
      McpInvocationContext.McpInvocationContext,
      Orchestrator.OrchestratorV2,
      Project.ProjectService,
      ThreadManagement.ThreadManagementService,
      FileSystem.FileSystem,
    ],
  })
    .annotate(Tool.Title, "Shape AutoLoop requirement")
    .annotate(McpSchema.EnabledWhen, McpInvocationContext.hiddenFromOutsideClients),
);
