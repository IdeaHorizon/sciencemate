/** Render only complete rectangular tables. Retain source strings (precision, IDs and formulas). */
export function delimitedPreview(mediaType: string, text: string, truncated = false): string[][] | null {
  const delimiter = mediaType === "text/csv" ? "," : mediaType === "text/tab-separated-values" ? "\t" : null;
  if (!delimiter || truncated || !text || text.length > 256_000) return null;

  const rows: string[][] = [];
  let row: string[] = [];
  let field = "";
  let quoted = false;
  let closed = false;
  let cells = 0;
  for (let i = text.charCodeAt(0) === 0xfeff ? 1 : 0; i <= text.length; i++) {
    const char = text[i];
    if (quoted) {
      if (char === undefined) return null;
      if (char !== '"') field += char;
      else if (text[i + 1] === '"') { field += '"'; i++; }
      else { quoted = false; closed = true; }
      continue;
    }
    if (char === undefined || char === delimiter || char === "\n" || char === "\r") {
      if (char === undefined && !row.length && !field && !closed) break;
      row.push(field);
      if (++cells > 6000 || row.length > 48) return null;
      field = "";
      closed = false;
      if (char !== delimiter) {
        if (row.length < 2 || (rows.length && rows[0].length !== row.length)) return null;
        rows.push(row);
        row = [];
        if (char === "\r" && text[i + 1] === "\n") i++;
      }
    } else if (closed) return null;
    else if (char === '"' && !field) quoted = true;
    else if (char === '"') return null;
    else field += char;
  }
  return rows.length > 1 ? rows : null;
}

export function likelyHeader(row: string[]): boolean {
  return new Set(row).size === row.length && row.every(value => /^\s*[\p{L}_]/u.test(value));
}
