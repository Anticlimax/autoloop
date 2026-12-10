import { afterEach, describe, expect, it, vi } from "vite-plus/test";

import { COMPOSER_CONTEXT_CLIPBOARD_MIME } from "@t3tools/shared/composerContextClipboard";

import { writePngToClipboard, writeTextToClipboard } from "./useCopyToClipboard";

describe("writeTextToClipboard", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("writes through the desktop clipboard and does not ask the page clipboard", async () => {
    const copyText = vi.fn().mockResolvedValue(undefined);
    const writeText = vi.fn().mockRejectedValue(new DOMException("denied", "NotAllowedError"));
    vi.stubGlobal("window", { desktopBridge: { copyText } });
    vi.stubGlobal("navigator", { clipboard: { writeText } });

    await expect(writeTextToClipboard("日报")).resolves.toBe(true);
    expect(copyText).toHaveBeenCalledWith("日报");
    expect(writeText).not.toHaveBeenCalled();
  });

  it("sends extra flavors through the desktop clipboard in the same write", async () => {
    const copyText = vi.fn().mockResolvedValue(undefined);
    const write = vi.fn();
    vi.stubGlobal("window", { desktopBridge: { copyText } });
    vi.stubGlobal("navigator", { clipboard: { write, writeText: vi.fn() } });

    await expect(
      writeTextToClipboard("日报", undefined, { "text/html": "<p>日报</p>" }),
    ).resolves.toBe(true);
    expect(copyText).toHaveBeenCalledWith("日报", { "text/html": "<p>日报</p>" });
    expect(write).not.toHaveBeenCalled();
  });

  it("reports a desktop clipboard failure instead of trying the page clipboard", async () => {
    const copyText = vi.fn().mockRejectedValue(new Error("denied"));
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("window", { desktopBridge: { copyText } });
    vi.stubGlobal("navigator", { clipboard: { writeText } });

    await expect(writeTextToClipboard("日报")).rejects.toMatchObject({
      _tag: "ClipboardWriteError",
    });
    expect(writeText).not.toHaveBeenCalled();
  });

  it("keeps caller-built rich HTML when attaching a context fragment", async () => {
    const write = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("window", {});
    vi.stubGlobal("navigator", { clipboard: { write, writeText: vi.fn() } });
    vi.stubGlobal(
      "ClipboardItem",
      class {
        constructor(readonly data: Record<string, Blob>) {}
      },
    );
    const fragment = JSON.stringify({ version: 1, source: {}, records: [] });
    const rich = "<p><strong>Message</strong></p>";

    await expect(
      writeTextToClipboard("Message", undefined, {
        [COMPOSER_CONTEXT_CLIPBOARD_MIME]: fragment,
        "text/html": rich,
      }),
    ).resolves.toBe(true);

    const items = write.mock.calls[0]![0] as Array<{ data: Record<string, Blob> }>;
    const html = await items[0]!.data["text/html"]!.text();
    expect(html).toContain(rich);
    expect(html).toContain("data-t3-context-fragment=");
  });
});

describe("writePngToClipboard", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("starts the write before the image is ready, so the click still counts", async () => {
    const write = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("navigator", { clipboard: { write } });
    vi.stubGlobal(
      "ClipboardItem",
      class {
        constructor(readonly data: Record<string, Promise<Blob>>) {}
      },
    );
    let finish: (png: Blob) => void = () => {};
    const png = new Promise<Blob>((resolve) => {
      finish = resolve;
    });

    const copied = writePngToClipboard(() => png);
    expect(write).toHaveBeenCalledTimes(1);
    const items = write.mock.calls[0]![0] as Array<{ data: Record<string, Promise<Blob>> }>;
    expect(items[0]!.data["image/png"]).toBe(png);
    finish(new Blob([], { type: "image/png" }));
    await expect(copied).resolves.toBe(true);
  });
});
