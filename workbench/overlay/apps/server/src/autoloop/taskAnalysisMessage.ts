import {
  ChatAttachmentId,
  type ChatFileAttachment,
  type MessageId,
  PersistChatAttachmentsError,
  PROVIDER_SEND_TURN_MAX_FILE_BYTES,
  PROVIDER_SEND_TURN_MAX_INPUT_CHARS,
  type ThreadId,
} from "@t3tools/contracts";
import { expandAssistantCitationsForProvider } from "@t3tools/shared/assistantCitations";
import { writeFileStringAtomically } from "@t3tools/shared/atomicWrite";
import * as Effect from "effect/Effect";

import {
  chatAttachmentStableKey,
  createDeterministicAttachmentId,
  resolveAttachmentPath,
} from "../attachmentStore.ts";
import * as ServerConfig from "../config.ts";

export const prepareAnalysisMessage = Effect.fn("AutoLoop.prepareAnalysisMessage")(function* (
  threadId: ThreadId,
  messageId: MessageId,
  text: string,
) {
  if (expandAssistantCitationsForProvider(text).length <= PROVIDER_SEND_TURN_MAX_INPUT_CHARS) {
    return { messageId, text, attachments: [] };
  }

  const bytes = new TextEncoder().encode(text);
  if (bytes.length > PROVIDER_SEND_TURN_MAX_FILE_BYTES) {
    return yield* new PersistChatAttachmentsError({ message: "分析材料超过单个附件的大小上限。" });
  }
  const id = createDeterministicAttachmentId(
    threadId,
    chatAttachmentStableKey(messageId, 0, bytes),
  );
  if (!id) return yield* new PersistChatAttachmentsError({ message: "无法生成分析材料附件编号。" });
  const attachment: ChatFileAttachment = {
    type: "file",
    id: ChatAttachmentId.make(id + "-txt"),
    name: "项目分析任务.txt",
    mimeType: "text/plain",
    sizeBytes: bytes.length,
    source: { _tag: "pasted-text" },
  };
  const { attachmentsDir } = yield* ServerConfig.ServerConfig;
  const filePath = resolveAttachmentPath({ attachmentsDir, attachment });
  if (!filePath)
    return yield* new PersistChatAttachmentsError({ message: "无法定位分析材料附件。" });
  yield* writeFileStringAtomically({ filePath, contents: text }).pipe(
    Effect.mapError(() => new PersistChatAttachmentsError({ message: "无法保存分析材料附件。" })),
  );
  return {
    messageId,
    text: "请读取附件《项目分析任务.txt》，按其中的要求完成分析。",
    attachments: [attachment],
  };
});
