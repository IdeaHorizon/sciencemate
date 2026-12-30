export const DEFAULT_WIDTH = 252;
export const MIN_WIDTH = 208;

// Below this width a 160px project list would leave less than 320px for chat.
export const MIN_PINNED_VIEWPORT = 480;

export function sidebarPinned(preferred: boolean, viewport: number) {
  return preferred && viewport >= MIN_PINNED_VIEWPORT;
}

// Keep the main workspace operable when the window shrinks. The preferred
// width is retained separately, so widening the window restores the choice.
export function sidebarWidth(preferred: number, viewport: number) {
  if (viewport >= MIN_PINNED_VIEWPORT && viewport < MIN_WIDTH + 320) return viewport - 320;
  const max = Math.max(MIN_WIDTH, Math.min(600, viewport - 560));
  const requested = Number.isFinite(preferred) && preferred > 0 ? preferred : DEFAULT_WIDTH;
  return Math.max(MIN_WIDTH, Math.min(max, Math.round(requested)));
}
