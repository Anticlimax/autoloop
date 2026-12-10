import { EnvironmentId } from "@t3tools/contracts";
import { expect, it, vi } from "vite-plus/test";
import { page } from "vite-plus/test/browser";
import stylesheet from "~/index.css?inline";
import { render } from "../../../test/render";
import ChatMarkdown from "../ChatMarkdown";
import { AutoLoopContext, createApi } from "./api";
import { AutoLoopWorkspace } from "./App";
import { DependencyGraph } from "./DependencyGraph";
import { columnKeys } from "./model";

function mountStyles() {
  const style = document.createElement("style");
  style.textContent = stylesheet;
  document.head.append(style);
  return { [Symbol.dispose]: () => style.remove() };
}

it.for([false, true])(
  "keeps grouped task counts and prerequisites accurate (server statistics: %s)",
  async (withStatistics) => {
    const slug = `sample-${withStatistics}`;
    const tasks = [
      { key: "source", title: "确认交付要求", group: "准备" },
      { key: "target", title: "实现交付流程", group: "实现" },
      { key: "unassigned", title: "补充测试数据", group: null },
      { key: "linked", title: "运行补充测试", group: "" },
      { key: "whitespace", title: "记录测试结果", group: " \t" },
      { key: "omitted", title: "回顾交付结果" },
      { key: "done", title: "完成项目准备", group: "准备", state: "Done" },
      { key: "cancelled", title: "取消的旧任务", group: "实现", state: "Cancelled" },
    ];
    const cards = tasks.map(({ key, title }, index) => ({
      task_key: key,
      task_number: `TASK-00${index + 1}`,
      title,
      status_label: "待执行",
      priority: "普通",
      updated_label: "时间未知",
    }));
    const payload = {
      project: { slug, name: "交付项目" },
      columns: columnKeys.map((key) => ({
        key,
        label: key,
        tasks:
          key === "ready"
            ? cards.filter((card) => card.task_key !== "done")
            : key === "done"
              ? [cards[6]]
              : [],
      })),
      graph: {
        revision: "revision",
        nodes: Object.fromEntries(
          tasks.map(({ key, group, state }) => [
            key,
            { group, state: state ?? "Todo", scope: [], artifact: "", architecture: "" },
          ]),
        ),
        links: [
          { from: "source", to: "target", kind: "hard_blocks", reason: "确认交付约定" },
          {
            from: "unassigned",
            to: "linked",
            kind: "contract_then_parallel",
            reason: "准备测试数据",
          },
        ],
        ...(withStatistics ? { groups: { 准备: 91, 实现: 93, 旧分组: 99 } } : {}),
      },
    };
    const fetch = vi.fn(async () => Response.json(payload));
    const api = createApi(fetch);
    const board = await api.board(slug, new AbortController().signal);
    const onOpen = vi.fn();

    await using screen = await render(
      <AutoLoopContext.Provider
        value={{ api, apiRoot: "autoloop:test", environmentId: EnvironmentId.make("local"), fetch }}
      >
        <DependencyGraph
          board={board}
          canOperate={false}
          onChange={vi.fn()}
          onOpen={onOpen}
          titleFor={(task) => task.title}
        />
      </AutoLoopContext.Provider>,
    );
    const group = screen.getByRole("combobox", { name: "分组" });
    const options = page.getByRole("option");
    await expect.element(group).toHaveTextContent("全部活跃任务 (6)");
    await group.click();
    await expect.element(options).toHaveLength(4);
    await expect.element(options.first()).toHaveTextContent("全部活跃任务 (6)");
    await expect.element(page.getByRole("option", { name: "准备 (1)" })).toBeVisible();
    await expect.element(page.getByRole("option", { name: "实现 (1)" })).toBeVisible();
    await page.getByRole("option", { name: "未分组 (4)" }).click();

    for (const { title } of tasks.slice(2, 6)) {
      await expect.element(screen.getByRole("button", { name: new RegExp(title) })).toBeVisible();
    }
    await expect
      .element(screen.getByRole("button", { name: /确认交付要求/ }))
      .not.toBeInTheDocument();
    await expect
      .element(screen.getByRole("button", { name: /运行补充测试/ }).getByText("接续 TASK-003"))
      .toBeVisible();

    await group.click();
    await page.getByRole("option", { name: "实现 (1)" }).click();
    const target = screen.getByRole("button", { name: /实现交付流程/ });
    await expect.element(target.getByText("组外前置 · TASK-001")).toBeVisible();
    await target.click();
    const details = screen.getByRole("complementary", { name: "任务关联详情" });
    await expect.element(details.getByText(/组外前置.*确认交付约定/)).toBeVisible();
    await details.getByRole("button", { name: "TASK-001" }).click();
    expect(onOpen).toHaveBeenCalledWith(expect.objectContaining({ task_key: "source" }));

    await screen.getByRole("button", { name: "连线图" }).click();
    await expect
      .element(screen.getByRole("button", { name: /实现交付流程/ }).getByText(/组外前置 1 项/))
      .toBeVisible();

    await screen.getByRole("checkbox", { name: "隐藏已完成" }).click();
    await group.click();
    await expect.element(options).toHaveLength(4);
    await expect.element(options.first()).toHaveTextContent("全部任务 (7)");
    await expect.element(page.getByRole("option", { name: "准备 (2)" })).toBeVisible();
    await expect.element(page.getByRole("option", { name: "实现 (1)" })).toBeVisible();
    await expect.element(page.getByRole("option", { name: "未分组 (4)" })).toBeVisible();
  },
);

it("opens the engine preview directly and applies one atomic selection without starting work", async () => {
  using _style = mountStyles();
  const proposalKey = "b".repeat(64);
  const previewHref = `/autoloop#/projects/sample/proposal/${proposalKey}`;
  {
    await using chat = await render(
      <ChatMarkdown
        cwd={undefined}
        environmentId={EnvironmentId.make("workbench-host")}
        text={`[预览看板变更](${previewHref})`}
      />,
    );
    await expect
      .element(chat.getByRole("link", { name: "预览看板变更" }))
      .toHaveAttribute("href", previewHref.replace("#", "?host=workbench-host#"));
  }
  const originalUrl = location.href;
  using _location = {
    [Symbol.dispose]: () => history.replaceState(history.state, "", originalUrl),
  };
  history.replaceState(history.state, "", new URL(previewHref, location.origin).hash);
  const project = { slug: "sample", name: "工作台", health: "healthy" };
  const board = {
    project,
    columns: columnKeys.map((key) => ({ key, label: key, tasks: [] })),
    graph: { revision: "revision", nodes: {}, links: [] },
  };
  const fetch = vi.fn(async (path: string, init?: RequestInit) => {
    if (path === "/overview")
      return Response.json({
        generated_at: "2026-12-08T00:00:00Z",
        summary: {
          active_projects: 1,
          running_tasks: 0,
          in_review_tasks: 0,
          pending_decisions: 0,
          done_today: 0,
        },
        projects: [
          { ...project, running: 0, in_review: 0, pending_decisions: 0, pending_tasks: 0, done: 0 },
        ],
      });
    if (path === "/inbox") return Response.json({ items: [] });
    if (path === "/projects/sample/board") return Response.json(board);
    if (path === `/projects/sample/graph/proposals/${proposalKey}`)
      return Response.json({
        key: proposalKey,
        preview_href: previewHref,
        revision: "revision",
        status: "done",
        thread: null,
        report: "",
        proposal_actions: [
          { op: "set_group", task: "SAMPLE-001", group: "验收", applicable: true },
          { op: "create_task", title: "核对支付入口", applicable: true },
          { op: "reopen_task", task: "SAMPLE-002", applicable: true },
        ],
      });
    if (path === "/projects/sample/graph/apply-proposal" && init?.method === "POST")
      return Response.json({ revision: "new-revision", applied: [{ index: 0 }, { index: 2 }] });
    return new Response("{}", { status: 404 });
  });
  await using _screen = await render(
    <AutoLoopContext.Provider
      value={{
        api: createApi(fetch),
        apiRoot: "autoloop:test",
        environmentId: EnvironmentId.make("local"),
        fetch,
      }}
    >
      <AutoLoopWorkspace
        httpBase="http://localhost"
        connectionIssue={undefined}
        canOperate
        hostSelector={null}
      />
    </AutoLoopContext.Provider>,
  );
  const dialog = page.getByRole("dialog", { name: "看板变更提案" });
  await dialog.getByRole("checkbox", { name: "核对支付入口" }).click();
  await dialog.getByRole("button", { name: "应用所选规划" }).click();
  await expect.element(dialog).not.toBeInTheDocument();
  expect(location.hash).toBe("#/projects/sample");
  const writes = fetch.mock.calls.filter(([, init]) => init?.method === "POST");
  expect(writes).toHaveLength(1);
  expect(writes[0]?.[0]).toBe("/projects/sample/graph/apply-proposal");
  expect(JSON.parse(String(writes[0]?.[1]?.body))).toEqual({
    key: expect.any(String),
    revision: "revision",
    proposal_key: proposalKey,
    selected_indices: [0, 2],
  });
});

it("starts project-wide AI analysis and keeps legacy report history and apply working", async () => {
  using _style = mountStyles();
  const fetch = vi.fn(async () => Response.json({}));
  const onChange = vi.fn();
  const older = {
    key: "old",
    revision: "old-revision",
    status: "done",
    report: "旧版梳理报告",
    thread: "old-thread",
  };
  const board = {
    project: { slug: "sample", name: "工作台" },
    columns: columnKeys.map((key) => ({ key, label: key, tasks: [] })),
    graph: { revision: "revision", nodes: {}, links: [] },
    analyses: [
      {
        ...older,
        key: "latest",
        revision: "revision",
        report: "最新梳理报告",
        proposal_actions: [
          {
            index: 0,
            op: "set_group",
            task: "SAMPLE-001",
            group: "交付",
            applicable: true,
            write_scope: [],
          },
        ],
      },
      older,
    ],
  };
  await using screen = await render(
    <AutoLoopContext.Provider
      value={{
        api: createApi(fetch),
        apiRoot: "autoloop:test",
        environmentId: EnvironmentId.make("local"),
        fetch,
      }}
    >
      <DependencyGraph
        board={board}
        canOperate
        onChange={onChange}
        onOpen={vi.fn()}
        titleFor={(task) => task.title}
      />
    </AutoLoopContext.Provider>,
  );
  await screen.getByRole("button", { name: "AI 重新梳理" }).click();
  await page.getByRole("button", { name: "开始分析" }).click();
  await expect.poll(() => onChange.mock.calls.length).toBe(1);
  expect(fetch).toHaveBeenCalledWith(
    "/projects/sample/graph-analysis",
    expect.objectContaining({
      body: expect.stringContaining('"task":null'),
    }),
  );
  await screen.getByRole("button", { name: "查看最新梳理建议 (1)" }).click();
  const dialog = page.getByRole("dialog", { name: "项目分析结果" });
  await dialog.getByText("历史梳理记录 (1)").click();
  await dialog.getByText("第 1 条 · 报告已交付").click();
  await expect.element(dialog.getByText("旧版梳理报告")).toBeVisible();
  await dialog.getByRole("button", { name: "应用所选规划" }).click();
  await expect.element(dialog).not.toBeInTheDocument();
  expect(fetch).toHaveBeenCalledWith(
    "/projects/sample/graph/apply-proposal",
    expect.objectContaining({
      body: expect.stringContaining('"analysis_key":"latest","selected_indices":[0]'),
    }),
  );
});

it("uses the engine decision for a hidden Done upstream and updates after validation", async () => {
  const tasks = [
    { key: "upstream", title: "刷新验证报告", state: "Done" },
    { key: "delivery", title: "读取报告", state: "Todo" },
    { key: "behavior", title: "依赖验证通过", state: "Todo" },
  ];
  const payload = (pass: boolean) => ({
    project: { slug: "refresh-edges", name: "验证任务图" },
    columns: columnKeys.map((key) => ({
      key,
      label: key,
      tasks: tasks
        .filter((task) => key === (task.state === "Done" ? "done" : "ready"))
        .map((task) => ({
          task_key: task.key,
          title: task.title,
          status_label: task.state,
          priority: "普通",
          updated_label: "刚刚",
        })),
    })),
    graph: {
      revision: "same-topology",
      nodes: Object.fromEntries(
        tasks.map((task) => [
          task.key,
          { state: task.state, scope: [], artifact: "", architecture: "" },
        ]),
      ),
      links: [
        {
          from: "upstream",
          to: "delivery",
          kind: "hard_blocks",
          input: "delivery",
          decision: "satisfied",
          reason: "读取报告内容",
        },
        {
          from: "upstream",
          to: "behavior",
          kind: "hard_blocks",
          input: "behavior",
          decision: pass ? "satisfied" : "behavior_unverified",
          reason: "要求刷新通过",
        },
      ],
    },
  });
  let passed = false;
  const fetch = vi.fn(async () => Response.json(payload(passed)));
  const api = createApi(fetch);
  const renderBoard = async () => {
    const board = await api.board("refresh-edges", new AbortController().signal);
    return (
      <AutoLoopContext.Provider
        value={{ api, apiRoot: "autoloop:test", environmentId: EnvironmentId.make("local"), fetch }}
      >
        <DependencyGraph
          board={board}
          canOperate={false}
          onChange={vi.fn()}
          onOpen={vi.fn()}
          titleFor={(task) => task.title}
        />
      </AutoLoopContext.Provider>
    );
  };

  await using screen = await render(await renderBoard());
  const delivery = screen.getByRole("button", { name: /读取报告/ });
  const behavior = screen.getByRole("button", { name: /依赖验证通过/ });
  const details = screen.getByRole("complementary", { name: "任务关联详情" });
  await expect.element(delivery.getByText("前置 1/1 已满足")).toBeVisible();
  await expect.element(behavior.getByText("前置 0/1 已满足")).toBeVisible();
  await delivery.click();
  await expect.element(details.getByText(/已满足 · 上游已交付/)).toBeVisible();
  await behavior.click();
  await expect.element(details.getByText(/未满足 · 业务验证尚未通过/)).toBeVisible();

  passed = true;
  await screen.rerender(await renderBoard());
  await expect.element(behavior.getByText("前置 1/1 已满足")).toBeVisible();
  await expect.element(details.getByText(/已满足 · 业务验证通过/)).toBeVisible();
});

it("confirms the displayed draft version with a valid intake key", async () => {
  const key = "c".repeat(32);
  const board = {
    project: { slug: "sample", name: "工作台" },
    columns: columnKeys.map((name) => ({ key: name, label: name, tasks: [] })),
    graph: { revision: "revision", nodes: {}, links: [] },
  };
  const draft = {
    project: board.project,
    version: 2,
    current_version: 2,
    receipt: null,
    plan: { title: "待确认计划", architecture: "", issues: [], can_confirm: true, steps: [] },
  };
  const fetch = vi.fn(async (path: string, init?: RequestInit) => {
    if (path === `/intake/${key}/confirm`) {
      const body = JSON.parse(String(init?.body));
      if (body.version !== 2 || !/^[0-9a-f]{32}$/.test(body.key)) {
        return Response.json({ error: "无效的计划确认" }, { status: 400 });
      }
      return Response.json({ ...draft, receipt: { task_key: "approved" } });
    }
    return Response.json(draft);
  });

  await using screen = await render(
    <AutoLoopContext.Provider
      value={{
        api: createApi(fetch),
        apiRoot: "autoloop:test",
        environmentId: EnvironmentId.make("local"),
        fetch,
      }}
    >
      <DependencyGraph
        board={board}
        canOperate
        draftKey={key}
        onChange={vi.fn()}
        onOpen={vi.fn()}
        titleFor={(task) => task.title}
      />
    </AutoLoopContext.Provider>,
  );
  await screen.getByRole("button", { name: "确认计划并执行" }).click();
  await expect.element(screen.getByRole("link", { name: "查看已提交任务" })).toBeVisible();
});
