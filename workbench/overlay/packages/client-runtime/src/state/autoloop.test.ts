import { describe, expect, it } from "vite-plus/test";
import { autoLoopRequestTimeout } from "./autoloop.ts";

describe("AutoLoop client deadlines", () => {
  it.each([
    "/intake/compile",
    "/tasks/case-1/human-brief",
    "/projects/p/worktrees",
    "/projects/p/worktrees/gc",
  ])("allows 60 seconds for %s", (path) => {
    expect(autoLoopRequestTimeout(path)).toBe(60_000);
  });

  it.each([
    "/intake/compile-extra",
    "/tasks/case-1/human-brief/extra",
    "/projects/p/graph/apply-proposal",
    "/projects/p/worktrees/gc-extra",
  ])("keeps the standard timeout for %s", (path) => {
    expect(autoLoopRequestTimeout(path)).toBe(10_000);
  });
});
