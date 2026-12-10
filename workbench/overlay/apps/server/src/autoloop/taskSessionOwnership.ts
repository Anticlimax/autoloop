/** AutoLoop owns recovery for its fenced attempts. */
export function isAutoLoopManagedAttempt(
  messageId: string | null | undefined,
  thread: { readonly createdBy?: string | null; readonly creationSource?: string | null },
): boolean {
  return (
    messageId?.startsWith("autoloop-") === true &&
    thread.createdBy === "agent" &&
    thread.creationSource === "mcp"
  );
}
