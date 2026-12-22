// One visible page owns both the outstanding requests and the pending work.
// Aborting a page must prevent workers from taking another batch, even if a
// transport resolves late instead of throwing AbortError.
export async function translatePage<T>(
  targets: T[],
  signal: AbortSignal,
  translate: (batch: T[], signal: AbortSignal) => Promise<boolean>,
): Promise<boolean> {
  let next = 0;
  let complete = true;
  const worker = async () => {
    while (!signal.aborted && next < targets.length) {
      const batch = targets.slice(next, next + 3);
      next += batch.length;
      try {
        if (!await translate(batch, signal)) complete = false;
      } catch {
        complete = false;
      }
    }
  };
  await Promise.all(Array.from({ length: Math.min(3, Math.ceil(targets.length / 3)) }, worker));
  return complete && !signal.aborted;
}
