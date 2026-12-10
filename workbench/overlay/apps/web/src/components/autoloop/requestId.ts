export function newRequestId() {
  // @effect-diagnostics-next-line cryptoRandomUUID:off - Browser form idempotency is synchronous.
  return crypto.randomUUID();
}
