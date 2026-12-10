import { EnvironmentId } from "@t3tools/contracts";
import { expect, it, vi } from "vite-plus/test";
import { page } from "vite-plus/test/browser";
import { render } from "../../../test/render";
import { AutoLoopContext, createApi } from "./api";
import { Projects } from "./Projects";
import type { AutoLoopFetch } from "./transport";
import "./tokens.css";
import "./styles.css";
import "./pages.css";

const project = {
  slug: "example",
  name: "Example",
  repo_path: "/repo",
  default_branch: "main",
  max_concurrent: 1,
  paused: false,
};

function projects(fetch: AutoLoopFetch, canOperate = true) {
  return (
    <div className="autoloop-shell">
      <AutoLoopContext.Provider
        value={{
          api: createApi(fetch),
          apiRoot: "autoloop:test",
          environmentId: EnvironmentId.make("local"),
          fetch,
        }}
      >
        <Projects
          canOperate={canOperate}
          onChange={vi.fn()}
          oldest={0}
          attention={false}
          revision={0}
          overview={{
            generated_at: "",
            summary: {
              active_projects: 1,
              running_tasks: 0,
              in_review_tasks: 0,
              pending_decisions: 0,
              done_today: 0,
            },
            projects: [
              {
                slug: project.slug,
                name: project.name,
                running: 0,
                in_review: 0,
                pending_decisions: 0,
                done: 0,
                health: "healthy",
              },
            ],
          }}
        />
      </AutoLoopContext.Provider>
    </div>
  );
}

async function openSettings() {
  await page.getByRole("button", { name: "Example的项目操作" }).click();
  await page.getByRole("menuitem", { name: "项目设置" }).click();
}

const archive = {
  source_path: "/repo/cancelled",
  branch: "refs/heads/cancelled",
  manifest_path: "/vault/cancelled/recovery.json",
};

it("opens cleanup from the project card and applies only after preview and confirmation", async () => {
  let applied = false;
  const fetch = vi.fn<AutoLoopFetch>(async (path, init) => {
    switch (path) {
      case "/projects":
        return Response.json({ projects: [project] });
      case "/projects/example/worktrees":
        return Response.json({
          project_slug: "example",
          active_count: 3,
          pending_gc_count: applied ? 0 : 3,
          archived_count: applied ? 1 : 0,
          archive_ttl_days: 5,
          archived: applied ? [archive] : [],
        });
      case "/projects/example/worktrees/gc":
        if (init?.method !== "POST") return Response.json({}, { status: 405 });
        if (init.body === JSON.stringify({ action: "preview" })) {
          return Response.json({
            dry_run: true,
            active_count: 3,
            candidate_count: applied ? 0 : 3,
            archived_count: applied ? 1 : 0,
            archive_ttl_days: 5,
            archived: applied ? [archive] : [],
            candidates: applied
              ? []
              : [
                  {
                    path: "/repo/idle-1",
                    branch: "refs/heads/merged",
                    detail: "已合入且干净",
                    action: "would_remove",
                  },
                  { path: "/repo/missing", detail: "目录已不存在", action: "would_prune_metadata" },
                  { path: "/repo/cancelled", detail: "保留未提交的文件", action: "would_archive" },
                ],
          });
        }
        if (init.body !== JSON.stringify({ action: "apply" })) {
          return Response.json({}, { status: 400 });
        }
        applied = true;
        return Response.json({
          dry_run: false,
          removed_count: 1,
          pruned_metadata_count: 1,
          archived_now: [archive],
        });
      default:
        return Response.json({}, { status: 404 });
    }
  });
  await using screen = await render(projects(fetch), { locale: "zh" });
  const trigger = screen.getByRole("button", { name: "Example的项目操作" });
  await expect.element(screen.getByRole("button", { name: "工作树清理" })).not.toBeInTheDocument();
  expect(fetch.mock.calls.every(([path]) => path === "/projects")).toBe(true);
  await trigger.click();
  await page.getByRole("menuitem", { name: "工作树清理" }).click();
  const dialog = screen.getByRole("dialog", { name: "工作树清理" });
  await expect.element(dialog.getByText("归档保留 5 天。")).toBeVisible();
  await expect.element(dialog.getByText("3", { exact: true }).first()).toBeVisible();
  const scanRequests = () => fetch.mock.calls.filter(([path]) => path.includes("/worktrees"));
  expect(scanRequests()).toHaveLength(1);
  const apply = dialog.getByRole("button", { name: "确认清理" });
  await expect.element(apply).toBeDisabled();
  await dialog.getByRole("button", { name: "预览清理计划" }).click();
  await expect.element(dialog.getByText("/repo/idle-1", { exact: true })).toBeVisible();
  await expect.element(dialog.getByText("refs/heads/merged", { exact: true })).toBeVisible();
  await expect.element(dialog.getByText("已合入且干净", { exact: true })).toBeVisible();
  await expect.element(dialog.getByText("清除残留 Git 登记", { exact: true })).toBeVisible();
  expect(scanRequests()).toHaveLength(1);
  expect(applied).toBe(false);
  await apply.click();
  await expect
    .element(dialog.getByText("已移除 1 个工作树，清除 1 条残留 Git 登记，本次归档 1 个工作树。"))
    .toBeVisible();
  await expect.element(apply).toBeDisabled();
  await dialog.getByText("归档恢复指引", { exact: true }).click();
  await expect.element(dialog.getByText(archive.manifest_path, { exact: true })).toBeVisible();
  await dialog.getByRole("button", { name: /关闭/ }).click();
  await expect.element(trigger).toHaveFocus();
  await openSettings();
  await expect.element(screen.getByRole("button", { name: "保存设置" })).toBeEnabled();
  await expect
    .element(screen.getByRole("region", { name: "工作树健康与清理" }))
    .not.toBeInTheDocument();
});

it.each([404, 405, 501])(
  "keeps project settings usable when worktree inventory returns HTTP %i",
  async (status) => {
    const fetch = vi.fn<AutoLoopFetch>(async (path) =>
      path === "/projects" ? Response.json({ projects: [project] }) : Response.json({}, { status }),
    );
    await using screen = await render(projects(fetch));
    await page.getByRole("button", { name: "Example的项目操作" }).click();
    await page.getByRole("menuitem", { name: "Worktree cleanup" }).click();
    const health = screen.getByRole("region", { name: "Worktree health and cleanup" });
    await expect
      .element(
        health.getByText(
          "Worktree cleanup is unavailable for this project on the current AutoLoop Engine.",
          { exact: true },
        ),
      )
      .toBeVisible();
    await expect
      .element(health.getByRole("button", { name: "Preview cleanup plan" }))
      .not.toBeInTheDocument();
    await screen.getByRole("button", { name: "Close", exact: true }).click();
    const scanCount = fetch.mock.calls.length;
    await openSettings();
    await expect.element(screen.getByRole("button", { name: "保存设置" })).toBeEnabled();
    expect(fetch.mock.calls).toHaveLength(scanCount);
  },
);

it("keeps the distribution and all five counts inside a narrow project card", async () => {
  const fetch = vi.fn<AutoLoopFetch>(async () => Response.json({ projects: [project] }));
  await using screen = await render(projects(fetch));
  await expect.element(screen.getByRole("link", { name: project.name })).toBeVisible();
  const card = document.querySelector<HTMLElement>(".project-card")!;
  card.style.width = "215px";
  card.querySelector("h2 a")!.textContent = "Logistics AI Assistant with a long project name";
  const boundary = card.getBoundingClientRect();
  const items = card.querySelectorAll<HTMLElement>(
    ".project-title, .project-counts > span, .distribution",
  );
  expect(items).toHaveLength(7);
  for (const item of items) {
    const bounds = item.getBoundingClientRect();
    expect(bounds.left).toBeGreaterThanOrEqual(boundary.left);
    expect(bounds.right).toBeLessThanOrEqual(boundary.right);
  }
});
