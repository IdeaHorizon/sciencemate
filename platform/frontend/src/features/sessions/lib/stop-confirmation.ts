/** Reopening a session must not reset a long-running stop to a fresh minute. */
export function stopConfirmationDelay(since: string | null | undefined, now: number): number {
  const started = since ? Date.parse(since) : NaN;
  const elapsed = Number.isFinite(started) ? Math.max(0, now - started) : 0;
  return Math.max(0, 60_000 - elapsed);
}
