import { EnvironmentId } from "@t3tools/contracts";
import { expect, it, vi } from "vite-plus/test";
import { render } from "../../../test/render";
import { AutoLoopContext, createApi } from "./api";
import { demoItems } from "./demo";
import { Inbox } from "./Inbox";
import type { Decision, Project } from "./model";

vi.mock("../../state/session", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../state/session")>()),
  useEnvironmentScope: () => true,
}));

it("keeps intake out of the inbox for operators while allowing decisions", async () => {
  const item = demoItems[0]!;
  const other = demoItems[2]!;
  const projects = [item, other].map<Project>(({ project_slug, project_name }) => ({
    slug: project_slug,
    name: project_name,
    health: "healthy",
    running: 0,
    in_review: 0,
    pending_decisions: 1,
    done: 0,
  }));
  const submit = vi.fn(async () => {});
  const fetch = vi.fn();
  const binding = {
    api: createApi(fetch),
    apiRoot: "autoloop:test",
    environmentId: EnvironmentId.make("local"),
    fetch,
  };
  const inbox = (items: Decision[], filter = "") => (
    <AutoLoopContext.Provider value={binding}>
      <Inbox
        items={items}
        projects={projects}
        filter={filter}
        sort="oldest"
        actions={{ phases: {}, submit, retry: vi.fn(), dismiss: vi.fn(), isSettling: () => false }}
        demo={false}
        clearFilter={vi.fn()}
      />
    </AutoLoopContext.Provider>
  );

  await using screen = await render(inbox([]));
  const intake = screen.getByRole("button", { name: "提交新需求" });
  await expect.element(screen.getByRole("heading", { name: "暂无待拍板项" })).toBeVisible();
  expect(intake.query()).toBeNull();

  await screen.rerender(inbox([item, other], item.project_slug));
  const group = screen.getByRole("region", { name: item.project_name });
  await expect.element(group).toBeVisible();
  expect(intake.query()).toBeNull();
  expect(screen.getByRole("region", { name: other.project_name }).query()).toBeNull();
  await group.getByRole("button", { name: "收起" }).click();
  expect(group.getByRole("article", { name: item.task_title }).query()).toBeNull();
  await group.getByRole("button", { name: "展开" }).click();
  const option = item.options[0]!;
  await group.getByRole("radio", { name: new RegExp(option.label) }).click();
  expect(submit).toHaveBeenCalledExactlyOnceWith(item, option, "");

  submit.mockClear();
  const perOrder = { key: "按整单", label: "按整单", recommended: false };
  fetch.mockResolvedValueOnce(
    new Response(
      JSON.stringify({
        items: [
          {
            ...item,
            business_choice: true,
            options: [{ key: "按吨", label: "按吨", recommended: true }, perOrder],
          },
        ],
      }),
    ),
  );
  const [business] = await binding.api.inbox(new AbortController().signal);
  expect(business).toBeDefined();
  await screen.rerender(inbox([business!]));
  await screen.getByRole("radio", { name: "按整单" }).click();
  expect(submit).toHaveBeenCalledExactlyOnceWith(business, perOrder, "");
});
