import { EnvironmentId, ProjectId, ProviderInstanceId } from "@t3tools/contracts";
import {
  autoLoopConsultationThreadId,
  splitAutoLoopConsultationMessage,
} from "@t3tools/shared/autoLoopConsultation";
import { expect, it, vi } from "vite-plus/test";
import { render } from "../../../test/render";
import { AutoLoopContext, createApi } from "./api";
import type { TaskDetail } from "./model";
import { TaskCopilotPanel } from "./TaskCopilotPanel";

const mocks = vi.hoisted(() => ({
  useQuietThreadShell: vi.fn(),
  create: vi.fn(),
  send: vi.fn(),
  navigate: vi.fn(),
  readProjects: vi.fn(),
  model: vi.fn(),
}));

vi.mock("../../hooks/useHandleNewThread", () => ({ useNewThreadHandler: vi.fn() }));
vi.mock("../../state/threads", () => ({
  threadEnvironment: { create: "create", startTurn: "send" },
}));
vi.mock("../../state/use-orchestration-command", () => ({
  useOrchestrationCommand: (command: string) => (command === "create" ? mocks.create : mocks.send),
}));
vi.mock("../../state/entities", () => ({
  readProjects: mocks.readProjects,
  useQuietThreadShell: mocks.useQuietThreadShell,
}));
vi.mock("../../providerInstances", () => ({
  resolveProjectDefaultProviderModelSelection: mocks.model,
}));
vi.mock("../ChatMarkdown", () => ({ default: ({ text }: { text: string }) => <p>{text}</p> }));
vi.mock("@tanstack/react-router", { spy: true });

it("sends fresh card evidence, retries with one message ID, and relinks the consultation from the card", async () => {
  const { useNavigate } = await import("@tanstack/react-router");
  vi.mocked(useNavigate).mockReturnValue(mocks.navigate);
  mocks.create.mockReset();
  mocks.send.mockReset();
  mocks.navigate.mockReset();
  const environmentId = EnvironmentId.make("consultation-host");
  const projectId = ProjectId.make("intended-project");
  const taskKey = "a".repeat(64);
  const expectedThreadId = autoLoopConsultationThreadId(taskKey);
  mocks.readProjects.mockReturnValue([
    { id: ProjectId.make("first-project"), environmentId, workspaceRoot: "/first" },
    { id: projectId, environmentId, workspaceRoot: "/intended" },
  ]);
  mocks.model.mockReturnValue({
    instanceId: ProviderInstanceId.make("devReplay"),
    model: "multi-turn",
  });
  const existingThread = {
    id: expectedThreadId,
    projectId,
    archivedAt: null,
    deletedAt: null,
    interactionMode: "plan",
    runtimeMode: "approval-required",
  };
  mocks.useQuietThreadShell.mockReturnValue(null);
  mocks.create.mockImplementation(() => {
    mocks.useQuietThreadShell.mockReturnValue(existingThread);
    return Promise.resolve({ _tag: "Success" });
  });
  mocks.send.mockResolvedValueOnce({ _tag: "Failure" }).mockResolvedValue({ _tag: "Success" });
  let detailReads = 0;
  const fetch = vi.fn(async (path: string) => {
    if (path === "/projects")
      return Response.json({
        projects: [
          { slug: "first", repo_path: "/first" },
          { slug: "intended", repo_path: "/intended" },
        ],
      });
    if (path === `/tasks/${taskKey}?integration=1`) {
      detailReads += 1;
      if (detailReads === 1) return new Response(null, { status: 503 });
      return Response.json({
        project: { slug: "intended", name: "目标项目" },
        task: {
          task_key: taskKey,
          task_number: "INT-101",
          title: "核对最新状态",
          status_label: "待集成",
          priority: "普通",
          updated_label: null,
        },
        state: "InReview",
        version: detailReads === 2 ? 28 : 31,
        spec_version: detailReads === 2 ? 1 : 3,
        technical_spec: {
          acceptance: [{ id: "receipt_check", method: "command", argv: ["private-argument"] }],
        },
        execution: {
          status: "review",
          head: "candidate-sha",
          evidence: "/review/receipt.txt",
          issue: "宿主验收通过，等待集成确认",
          receipt: "review-receipt",
          integration_readback:
            detailReads === 3
              ? {
                  branch: "autoloop/integration",
                  candidate: "candidate-sha",
                  branch_head: "branch-sha",
                  contains_candidate: true,
                }
              : {
                  branch: "autoloop/integration",
                  candidate: "candidate-sha",
                  branch_head: null,
                  contains_candidate: null,
                },
          outcome: {
            profile: "host",
            status: "passed",
            scenarios: [{ id: "receipt_check", status: "passed", actual: "已读回实际证据" }],
          },
        },
        recent_events: [],
        pending_decisions: [],
        steps: [],
      });
    }
    if (path === `/tasks/${taskKey}/notes`)
      return Response.json({
        notes: [
          {
            id: "historical-note",
            kind: "answer",
            pinned: false,
            created_at: "2026-12-09T03:00:00Z",
            content: "原有问答仍然可查",
          },
        ],
      });
    return new Response(null, { status: 404 });
  });
  const detail = {
    project: { slug: "intended", name: "目标项目" },
    task: { task_key: taskKey, task_number: "INT-101", title: "核对状态" },
    state: "Todo",
    version: 29,
    spec_version: 1,
  } as TaskDetail;
  const api = createApi(fetch);
  const panel = (key: string) => (
    <AutoLoopContext value={{ apiRoot: "consultation-host", environmentId, fetch, api }}>
      <TaskCopilotPanel
        key={key}
        detail={detail}
        canOperate
        onApplied={vi.fn()}
        onRefresh={vi.fn()}
      />
    </AutoLoopContext>
  );
  await using screen = await render(panel("first"));
  await screen.getByRole("textbox").fill("还有哪些验收项？");
  for (const readCount of [1, 2]) {
    await screen.getByRole("button", { name: "问 AI" }).click();
    await vi.waitFor(() => expect(detailReads).toBe(readCount));
    await expect
      .element(screen.getByText("暂时无法读取当前卡片状态，问题已保留。请重试。"))
      .toBeVisible();
    expect(mocks.create).not.toHaveBeenCalled();
    expect(mocks.send).not.toHaveBeenCalled();
  }
  await screen.getByRole("button", { name: "问 AI" }).click();
  await expect.element(screen.getByRole("alert")).toBeVisible();
  expect(mocks.navigate).not.toHaveBeenCalled();

  await screen.getByRole("button", { name: "问 AI" }).click();
  await vi.waitFor(() =>
    expect(mocks.navigate).toHaveBeenCalledWith({
      to: "/$environmentId/$threadId",
      params: { environmentId, threadId: expectedThreadId },
    }),
  );
  expect(mocks.create).toHaveBeenCalledExactlyOnceWith({
    environmentId,
    input: expect.objectContaining({
      threadId: expectedThreadId,
      projectId,
      interactionMode: "plan",
      runtimeMode: "approval-required",
    }),
  });
  const sent = mocks.send.mock.calls[0]?.[0];
  const message = splitAutoLoopConsultationMessage(sent.input.message.text);
  expect(message?.questionAndSource).toMatch(/^还有哪些验收项？\n\n来自 AutoLoop 卡片/);
  expect(message?.questionAndSource).not.toContain("candidate_commit");
  expect(message?.record).toContain('"candidate_commit": "candidate-sha"');
  expect(sent.input.message.text).toContain("规格 v3");
  expect(sent.input.message.text).not.toContain("规格 v1");
  expect(sent.input.message.text).not.toContain("规格 v29");
  expect(sent.input.message.text).toContain(`/autoloop#/projects/intended/${taskKey}`);
  expect(sent.input.message.text).toContain('"status": "待集成"');
  expect(sent.input.message.text).toContain('"reason": "宿主验收通过，等待集成确认"');
  expect(sent.input.message.text).toContain('"candidate_commit": "candidate-sha"');
  expect(sent.input.message.text).toContain('"receipt_id": "review-receipt"');
  expect(sent.input.message.text).toContain('"evidence_path": "/review/receipt.txt"');
  expect(sent.input.message.text).toContain("已读回实际证据");
  expect(sent.input.message.text).toContain('"branch": "autoloop/integration"');
  expect(sent.input.message.text).toContain('"contains_candidate": true');
  expect(sent.input.message.text).not.toContain("ledger_integration_commit");
  expect(sent.input.message.text).not.toContain("private-argument");
  expect(sent.input.message.text).not.toContain("autoloop_tasks");
  expect(detailReads).toBe(3);
  expect(mocks.send.mock.calls[1]?.[0]).toEqual(sent);
  expect(fetch.mock.calls.every(([path]) => !path.endsWith("/ask"))).toBe(true);

  await screen.rerender(panel("after-refresh"));
  await expect
    .element(screen.getByRole("link", { name: "打开咨询记录" }))
    .toHaveAttribute("href", `/${environmentId}/${expectedThreadId}`);
  await expect.element(screen.getByText("原有问答仍然可查")).toBeVisible();
  await screen.getByRole("textbox").fill("当前是否合入本地集成分支？");
  await screen.getByRole("button", { name: "问 AI" }).click();
  await vi.waitFor(() => expect(mocks.send).toHaveBeenCalledTimes(3));
  const followup = mocks.send.mock.calls[2]?.[0];
  expect(followup.input.message.text).toContain('"contains_candidate": null');
  expect(followup.input.message.text).not.toContain('"contains_candidate": false');
});
