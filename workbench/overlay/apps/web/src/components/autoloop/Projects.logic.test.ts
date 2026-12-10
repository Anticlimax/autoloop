import { describe, expect, it } from "@effect/vitest";
import { pendingColumn, taskTitle } from "./Projects";

describe("pendingColumn", () => {
  it("places cards by Engine state and lane even when their status label is overridden", () => {
    expect(pendingColumn("待 Agent 领取", { state: "Backlog" })).toBe("planning");
    expect(pendingColumn("等待前置任务", { state: "Ready", lane: "run_queue" })).toBe("runway");
    expect(pendingColumn("待安排", { state: "Todo", lane: "roadmap" })).toBe("planning");
    expect(pendingColumn("待安排", { state: "Todo", lane: "external_wait" })).toBe("other");
    expect(pendingColumn("遇到阻碍", { state: "Blocked", lane: "run_queue" })).toBe("other");
  });
});

describe("taskTitle", () => {
  it("removes the imported project prefix and source identifier", () => {
    expect(
      taskTitle({
        task_key: "task-1",
        task_number: "DEMO-017",
        linear_identifier: "DEMO-017",
        title: "[示例项目] [DEMO-017] 调整视角",
        status_label: "待排期",
        priority: "高",
        updated_label: "今天",
      }),
    ).toBe("调整视角");
  });

  it("keeps a meaningful milestone after removing the project prefix", () => {
    expect(
      taskTitle({
        task_key: "task-2",
        task_number: "DEMO-003",
        linear_identifier: "DEMO-003",
        title: "[示例项目] [M2/T06] 实现阶段切换",
        status_label: "待排期",
        priority: "紧急",
        updated_label: "今天",
      }),
    ).toBe("[M2/T06] 实现阶段切换");
  });

  it("keeps native task titles unchanged", () => {
    expect(
      taskTitle({
        task_key: "task-3",
        title: "优化任务卡视觉层级",
        status_label: "进行中",
        priority: "普通",
        updated_label: "今天",
      }),
    ).toBe("优化任务卡视觉层级");
  });

  it("provides a useful title for an empty task", () => {
    expect(taskTitle(undefined)).toBe("项目任务");
  });
});
