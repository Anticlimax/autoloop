import { ThreadId } from "@t3tools/contracts";

const consultationPrefix = "autoloop-consultation-";
export const autoLoopConsultationSummary = "提问时的任务记录";
const detailsOpen = `\n\n<details><summary>${autoLoopConsultationSummary}</summary>\n\n`;
const detailsClose = "\n\n</details>";

export function autoLoopConsultationThreadId(taskKey: string): ThreadId {
  return ThreadId.make(consultationPrefix + taskKey);
}

export function isAutoLoopConsultationThread(threadId: ThreadId): boolean {
  return threadId.startsWith(consultationPrefix);
}

export function formatAutoLoopConsultationMessage(questionAndSource: string, record: string) {
  return questionAndSource + detailsOpen + record + detailsClose;
}

export function splitAutoLoopConsultationMessage(text: string) {
  const boundary = text.lastIndexOf(detailsOpen);
  if (boundary < 0 || !text.endsWith(detailsClose)) return null;
  return {
    questionAndSource: text.slice(0, boundary),
    record: text.slice(boundary + detailsOpen.length, -detailsClose.length),
  };
}
