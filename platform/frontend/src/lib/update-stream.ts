import type { UpdateStatus } from "./api";

export type UpdateDownloadProgress = {
  stage: "checking" | "downloading" | "extracting" | "verifying" | "staging";
  downloaded_bytes: number;
  total_bytes: number | null;
  bytes_per_second: number;
};

/** Read complete SSE frames, including frames split across network chunks. */
export async function readUpdateStream(
  response: Response,
  onProgress: (progress: UpdateDownloadProgress) => void,
  interrupted: string,
): Promise<UpdateStatus> {
  // An older installed backend may still answer with JSON.
  if (!response.headers.get("content-type")?.includes("text/event-stream")) return response.json();
  if (!response.body) throw new Error(interrupted);
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    while (true) {
      const { value, done } = await reader.read();
      buffer += decoder.decode(value, { stream: !done });
      const frames = buffer.split(/\r?\n\r?\n/);
      buffer = frames.pop() ?? "";
      for (const frame of frames) {
        const data = frame.split(/\r?\n/).filter((line) => line.startsWith("data:"))
          .map((line) => line.slice(5).trimStart()).join("\n");
        if (!data) continue; // keep-alive comment
        const event = JSON.parse(data);
        if (event.type === "progress") onProgress(event as UpdateDownloadProgress);
        else if (event.type === "error") throw new Error(event.message || interrupted);
        else if (event.type === "done") return event.status as UpdateStatus;
      }
      if (done) throw new Error(interrupted);
    }
  } finally {
    await reader.cancel();
    reader.releaseLock();
  }
}
