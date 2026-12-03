"use client";

import { Loader2 } from "lucide-react";

import { downloadPercent, sayWhatIsHappening } from "@/features/update/say-what-is-happening";
import type { UpdateDownloadProgress } from "@/lib/api";
import type { UpdatePhase } from "@/features/update/useUpdate";
import { useT } from "@/shared/i18n";

/**
 * 真实下载进度与当前阶段。横幅和关于页都用它 —— 各画一份，
 * 两处会各自演化（关于页曾经只把按钮变灰，横幅换一行字，两边都「对」）。
 */
export function UpdateProgress({ phase, version, progress }: {
  phase: UpdatePhase; version: string | null | undefined; progress?: UpdateDownloadProgress | null;
}) {
  const t = useT();
  const said = sayWhatIsHappening(phase, version, progress, t);
  const percent = downloadPercent(progress);
  if (!said) return null;
  return (
    <span className="update-progress" role="status" aria-live="polite">
      <span className="update-progress-label">
        <Loader2 size={14} aria-hidden="true" className="is-spinning" />
        <span>{said}</span>
      </span>
      {phase === "installing" && progress?.stage === "downloading" ? (
        <progress max={100} value={percent ?? undefined}
          aria-label={t({ zh: "更新下载进度", en: "Update download progress" })} />
      ) : null}
    </span>
  );
}
