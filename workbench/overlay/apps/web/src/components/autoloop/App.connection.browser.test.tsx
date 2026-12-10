import { EnvironmentId } from "@t3tools/contracts";
import { expect, it, vi } from "vite-plus/test";
import { render } from "../../../test/render";
import { AutoLoopWorkspace } from "./App";
import { AutoLoopContext, createApi } from "./api";

vi.mock("../../hooks/useTheme", () => ({ useTheme: () => ({ resolvedTheme: "dark" }) }));

it("loads when the host becomes ready and shows an HTTP failure from that host", async () => {
  const fetch = vi.fn(async () => new Response("{}", { status: 503 }));
  const binding = {
    api: createApi(fetch),
    apiRoot: "autoloop:test",
    environmentId: EnvironmentId.make("local"),
    fetch,
  };
  const workspace = (httpBase: string | null) => (
    <AutoLoopContext.Provider value={binding}>
      <AutoLoopWorkspace
        httpBase={httpBase}
        connectionIssue={undefined}
        canOperate={false}
        hostSelector={null}
      />
    </AutoLoopContext.Provider>
  );
  await using screen = await render(workspace(null));
  expect(fetch).not.toHaveBeenCalled();
  expect(screen.container.textContent).not.toContain("暂时无法连接");
  await screen.rerender(workspace("http://localhost"));
  await expect.element(screen.getByText("工作台请求返回 HTTP 503。")).toBeVisible();
});

it("shows recorded pickup data without adding a polling panel", async () => {
  const url = location.href;
  using _location = { [Symbol.dispose]: () => history.replaceState(history.state, "", url) };
  history.replaceState(history.state, "", "#/");
  const failure = "接单主机缺少对应的项目记录";
  const lastPollAt = "2026-12-09T12:00:00.000Z";
  const historyResponse = { lastPollAt, lastSuccessAt: null, lastFailureReason: failure };
  let pickup: object = { ...historyResponse, pollState: "problem" };
  const fetch = vi.fn(async (path: string) => {
    if (path === "/workspace/pickup-status") return Response.json(pickup);
    if (path === "/inbox") return Response.json({ items: [] });
    return Response.json({}, { status: 503 });
  });
  const binding = {
    api: createApi(fetch),
    apiRoot: "autoloop:test",
    environmentId: EnvironmentId.make("local"),
    fetch,
  };
  const workspace = (httpBase: string) => (
    <AutoLoopContext.Provider value={binding}>
      <AutoLoopWorkspace
        httpBase={httpBase}
        connectionIssue={undefined}
        canOperate={false}
        hostSelector={null}
      />
    </AutoLoopContext.Provider>
  );
  await using screen = await render(workspace("http://localhost:1"));
  await expect.element(screen.getByText(`最近接单失败原因 ${failure}`)).toBeVisible();
  pickup = { lastSuccessAt: lastPollAt, pollState: "idle" };
  await screen.rerender(workspace("http://localhost:2"));
  await expect.element(screen.getByText(/^最近成功接单/)).toBeVisible();
  await expect.element(screen.getByText(`最近接单失败原因 ${failure}`)).not.toBeInTheDocument();
  expect(
    screen.container.querySelector(".workspace-pickup-status time")?.getAttribute("datetime"),
  ).toBe(lastPollAt);
  expect(screen.container.querySelector(".workspace-pickup-status details")).toBeNull();
});

it("keeps product metrics in one row and hides the internal delivery cohort", async () => {
  const url = location.href;
  using _location = { [Symbol.dispose]: () => history.replaceState(history.state, "", url) };
  history.replaceState(history.state, "", "#/projects");

  const overview = {
    generated_at: "2026-12-06T06:44:00+08:00",
    summary: {
      active_projects: 5,
      running_tasks: 1,
      in_review_tasks: 0,
      pending_decisions: 0,
      done_today: null,
      done_today_verified: 41,
    },
    projects: [
      ["autoloop-engine", "AutoLoop Engine"],
      ["workbench", "AutoLoop 工作台"],
      ["game", "Sample Game"],
      ["sample-project", "Sample Project"],
      ["logistics", "Sample Logistics Project"],
    ].map(([slug, name]) => ({
      slug,
      name,
      health: "healthy",
      running: slug === "workbench" ? 1 : 0,
      in_review: 0,
      pending_decisions: 0,
      pending_tasks: 0,
      done: 0,
    })),
  };
  const scores = {
    "/overview": {
      target: 20,
      total: 20,
      first_on_time: 13,
      delivered: 20,
      over_budget: 7,
      pending: 0,
    },
    "/overview?delivery_cohort=2": {
      cohort: 2,
      target: 20,
      total: 5,
      first_on_time: 3,
      delivered: 4,
      over_budget: 1,
      pending: 1,
    },
  };
  const fetch = vi.fn(async (path: string) => {
    if (path === "/inbox") return Response.json({ items: [] });
    if (path === "/overview" || path === "/overview?delivery_cohort=2") {
      return Response.json({ ...overview, delivery_score: scores[path] });
    }
    return new Response("{}", { status: 404 });
  });
  const binding = {
    api: createApi(fetch),
    apiRoot: "autoloop:test",
    environmentId: EnvironmentId.make("local"),
    fetch,
  };
  await using screen = await render(
    <AutoLoopContext.Provider value={binding}>
      <AutoLoopWorkspace
        httpBase="http://localhost"
        connectionIssue={undefined}
        canOperate={false}
        hostSelector={null}
      />
    </AutoLoopContext.Provider>,
  );

  const metrics = screen.getByRole("region", { name: "项目统计" });
  await expect.element(metrics.getByText("活跃项目")).toBeVisible();
  await expect.element(metrics.getByText("今日完成")).toBeVisible();
  await expect.element(metrics.getByText("41", { exact: true })).toBeVisible();
  expect(metrics.element().textContent ?? "").not.toContain("首轮十分钟内可用");
  expect(metrics.element().textContent ?? "").not.toContain("第 1 批");
  expect(metrics.element().querySelectorAll(":scope > *").length).toBe(5);
  expect(document.querySelector("aside.sidebar")).toBeNull();
  await expect.element(screen.getByRole("navigation", { name: "主要导航" })).toBeVisible();
  expect(fetch.mock.calls.find(([path]) => path.startsWith("/overview"))?.[0]).toBe("/overview");
});

it("recovers the board after one interrupted read and keeps its empty lanes", async () => {
  const previous = location.href;
  using _location = { [Symbol.dispose]: () => history.replaceState(history.state, "", previous) };
  history.replaceState(history.state, "", "#/projects/fixture");
  const project = {
    slug: "fixture",
    name: "物流",
    health: "healthy",
    running: 0,
    in_review: 0,
    pending_decisions: 0,
    done: 0,
  };
  let reads = 0;
  const fetch = vi.fn(async (path: string) => {
    if (path === "/inbox") return Response.json({ items: [] });
    if (path === "/overview")
      return Response.json({
        projects: [project],
        generated_at: "2026-12-10",
        summary: {
          active_projects: 1,
          running_tasks: 0,
          in_review_tasks: 0,
          pending_decisions: 0,
          done_today: 0,
        },
      });
    if (path === "/projects/fixture/board") {
      if (++reads === 1) return new Response(null, { status: 503 });
      return Response.json({
        project,
        columns: ["waiting_human", "ready", "in_progress", "in_review", "done"].map((key) => ({
          key,
          label: key,
          tasks: [],
        })),
      });
    }
    return Response.json({}, { status: 404 });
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
      <AutoLoopWorkspace
        httpBase="http://localhost"
        connectionIssue={undefined}
        canOperate={false}
        hostSelector={null}
      />
    </AutoLoopContext.Provider>,
  );
  await expect.element(screen.getByRole("button", { name: "列状看板" })).toBeVisible();
  expect(screen.container.querySelector(".board")?.children.length).toBe(7);
  expect(reads).toBe(2);
});
