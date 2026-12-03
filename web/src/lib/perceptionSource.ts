/**
 * One ordering rule for the perception status. Stream events carry the service's order (seq) and always apply.
 * A GET /dashboard/perception-status answer has no seq, so it applies only if no perception event arrived after
 * the request was sent; otherwise it may describe an older state and is dropped. Operation responses (restart,
 * enrol) are never applied as state: they only produce the operation's message, and a GET follows.
 */
export function perceptionOrder() {
  let events = 0;
  return {
    /** A perception_status event was applied. */
    onEvent() {
      events += 1;
    },
    /** Call before sending a GET; pass the token to accept() with the answer. */
    begin(): number {
      return events;
    },
    /** Whether a GET answer started at `token` is still the newest information. */
    accept(token: number): boolean {
      return token === events;
    },
  };
}
