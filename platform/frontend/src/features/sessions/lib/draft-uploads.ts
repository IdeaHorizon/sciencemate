import { formatBytes } from "../../../shared/format/numbers.ts";
import type { SubmissionFiles } from "../../chat/lib/answer.ts";

export type DraftUpload = {
  name: string;
  sha256?: string;
  sizeBytes?: number;
  staged?: boolean;
  uploadId?: string;
  retryOf?: string;
};

export type UploadGroup = {
  key: string;
  names: string[];
  labels: string[];
  uploadId?: string;
  retryOf?: string;
};

// Reattaching a saved batch sends the original files, never the earlier instruction.
export function uploadGroups(rows: DraftUpload[]): UploadGroup[] {
  const groups = new Map<string, UploadGroup>();
  for (const row of rows) {
    if (!row.staged || (!row.uploadId && !row.retryOf)) continue;
    const key = row.retryOf ? "retry:" + row.retryOf : "upload:" + row.uploadId;
    const label = row.name + (typeof row.sizeBytes === "number" ? " · " + formatBytes(row.sizeBytes) : "")
      + (row.sha256 ? " · " + row.sha256.slice(0, 8) : "");
    const previous = groups.get(key);
    if (previous) {
      previous.names.push(row.name);
      previous.labels.push(label);
    } else {
      groups.set(key, { key, names: [row.name], labels: [label], uploadId: row.uploadId, retryOf: row.retryOf });
    }
  }
  return [...groups.values()];
}

export function addUpload(picked: UploadGroup[], next: UploadGroup) {
  // Replacing a retry group never removes newly uploaded files.
  return [...picked.filter(item => item.key !== next.key && !(next.retryOf && item.retryOf)), next];
}

export function uploadIssue(picked: UploadGroup[]) {
  const names = picked.flatMap(group => group.names);
  if (new Set(names).size !== names.length) return "duplicate";
  if (names.length > 32) return "limit";
}

export function submissionFiles(picked: UploadGroup[]): SubmissionFiles {
  return {
    uploadIds: picked.flatMap(item => item.uploadId ? [item.uploadId] : []),
    retryOf: picked.find(item => item.retryOf)?.retryOf,
  };
}
