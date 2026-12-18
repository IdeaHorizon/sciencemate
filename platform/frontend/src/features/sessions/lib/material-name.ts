// Suggest a separate material. Only the server can decide whether a name is
// still free, and its normal upload path never overwrites existing data.
export function nextMaterialName(name: string, taken: readonly string[]) {
  const suffix = name.match(/(?:\.tar)?\.[^.]+$/i)?.[0] ?? "";
  const stem = name.slice(0, name.length - suffix.length) || "data";
  const match = stem.match(/-v([1-9]\d{0,5})$/i);
  const base = match ? stem.slice(0, -match[0].length) : stem;
  const existing = new Set(taken.map(f => f.normalize().toLowerCase()));
  let n = match ? Number(match[1]) + 1 : 2;
  // Reserve space for .ref and a version suffix on common filesystems.
  let prefix = base;
  while (prefix && new TextEncoder().encode(prefix + suffix).length > 240) {
    prefix = Array.from(prefix).slice(0, -1).join("");
  }
  let candidate: string;
  do {
    candidate = `${prefix || "data"}-v${n++}${suffix}`;
  } while (existing.has(candidate.normalize().toLowerCase()));
  return candidate;
}
