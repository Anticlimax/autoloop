import { useState } from "react";
import { expect, it, vi } from "vite-plus/test";
import stylesheet from "~/index.css?inline";
import { page } from "vite-plus/test/browser";
import { render } from "../../../test/render";
import { AnalysisResultsDialog } from "./AnalysisResultsDialog";

const analysis = {
  key: "analysis",
  revision: "revision",
  thread: "analysis-thread",
  status: "done",
  report:
    "## 首店验收\n\n建议先完成首店收银验收。\n\n" +
    "验证范围包括续办、支付、签署和到账。\n\n".repeat(22) +
    "```json\n[]\n```",
  proposal_actions: [
    {
      index: 5,
      op: "set_group",
      task_number: "DEMO-020",
      group: "首店准备",
      applicable: true,
      write_scope: [],
    },
    {
      index: 8,
      op: "archive_task",
      task_number: "DEMO-072",
      applicable: false,
      blocked_reason: "仍有任务依赖这张卡",
      write_scope: [],
    },
  ],
};

function mountStyles() {
  const style = document.createElement("style");
  style.textContent = stylesheet;
  document.head.append(style);
  return { [Symbol.dispose]: () => style.remove() };
}

it.for([
  { width: 1280, height: 800 },
  { width: 390, height: 844 },
])("keeps the report and proposal controls usable at %j", async ({ width, height }) => {
  await page.viewport(width, height);
  using _style = mountStyles();
  const onApply = vi.fn(async () => {});
  function Fixture() {
    const [open, setOpen] = useState(false);
    return (
      <AnalysisResultsDialog
        analysis={analysis}
        environmentId="environment"
        revision="revision"
        history={[]}
        pending={false}
        open={open}
        onOpenChange={setOpen}
        cardName={(key) => key}
        canApply
        applying={false}
        onApply={onApply}
      />
    );
  }

  await using screen = await render(<Fixture />);
  await screen.getByRole("button", { name: "查看最新梳理建议 (2)" }).click();
  const dialog = page.getByRole("dialog", { name: "项目分析结果" });
  await expect.element(dialog.getByRole("heading", { name: "首店验收" })).toBeVisible();
  await expect
    .element(dialog.getByRole("link", { name: "打开分析会话" }))
    .toHaveAttribute("href", "/environment/analysis-thread");
  const apply = dialog.getByRole("button", { name: "应用所选规划" });
  await expect.element(apply).toBeEnabled();
  const panel = dialog.element().querySelector<HTMLElement>("[data-slot=scroll-area-viewport]")!;
  expect(panel.scrollTop).toBe(0);
  expect(panel.scrollHeight).toBeGreaterThan(panel.clientHeight);
  const bounds = dialog.element().getBoundingClientRect();
  expect(bounds.width).toBeLessThanOrEqual(width + 1);
  expect(apply.element().getBoundingClientRect().bottom).toBeLessThanOrEqual(height + 1);

  const blocked = dialog.getByRole("checkbox", { name: /DEMO-072/ });
  await expect.element(blocked).toBeDisabled();
  const selectable = dialog.getByRole("checkbox", { name: /DEMO-020/ });
  await selectable.click();
  await expect.element(apply).toBeDisabled();
  await selectable.click();
  await apply.click();
  expect(onApply).toHaveBeenCalledExactlyOnceWith([5]);
});

it("opens a linked proposal and applies only the checked, supported changes", async () => {
  using _style = mountStyles();
  const onApply = vi.fn(async () => {});
  await using _screen = await render(
    <AnalysisResultsDialog
      analysis={{
        ...analysis,
        thread: "",
        report: "",
        proposal_actions: [
          ...analysis.proposal_actions,
          { index: 2, op: "create_task", title: "补齐收银验收", applicable: true, write_scope: [] },
          { index: 3, op: "reopen_task", task: "DEMO-007", applicable: true, write_scope: [] },
          {
            index: 4,
            op: "add_edge",
            from: "DEMO-020",
            to: "DEMO-007",
            applicable: true,
            write_scope: [],
          },
          { index: 9, op: "unknown", title: "新协议操作", applicable: true, write_scope: [] },
        ],
      }}
      environmentId="environment"
      revision="revision"
      history={[]}
      pending={false}
      open
      direct
      onOpenChange={() => {}}
      cardName={(key) => key}
      canApply
      applying={false}
      onApply={onApply}
    />,
  );
  const dialog = page.getByRole("dialog", { name: "看板变更提案" });
  await expect.element(dialog.getByRole("group", { name: /拟重开/ })).toBeVisible();
  await expect.element(dialog.getByRole("group", { name: /拟改连线/ })).toBeVisible();
  await dialog.getByRole("checkbox", { name: "补齐收银验收" }).click();
  await dialog.getByRole("button", { name: "应用所选规划" }).click();
  expect(onApply).toHaveBeenCalledExactlyOnceWith([3, 4, 5]);
});
