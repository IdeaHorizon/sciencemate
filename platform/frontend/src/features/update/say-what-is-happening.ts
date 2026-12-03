/**
 * 更新**正在进行**时这一刻该说哪句话 —— 横幅和关于页同一份（应用更新的视觉反馈，10-19）。
 *
 * 以前点了「更新」之后：关于页只是把按钮变灰，那行字还写着「有新版本 X」；横幅换了一行小字。
 * 下载 + 校验要十几秒（本机 0.5.6 → 0.5.7 实测 13.6 s），人看到的是「点了没反应」；
 * 「正在重启」只停 1 ms 窗口就被换掉，人看到的是「过一会自己刷新了」。
 *
 * 纯函数：按下载字节数和实际阶段生成文案。
 */
import type { Phrase } from "@/shared/i18n";
import type { UpdatePhase } from "./useUpdate";
import type { UpdateDownloadProgress } from "@/lib/api";

type Translate = (phrase: Phrase, fields?: Record<string, string | number>) => string;

export function downloadPercent(progress: UpdateDownloadProgress | null | undefined): number | null {
  if (!progress?.total_bytes || progress.total_bytes <= 0) return null;
  return Math.max(0, Math.min(100, Math.floor(progress.downloaded_bytes / progress.total_bytes * 100)));
}

function size(bytes: number): string {
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${Math.max(0, Math.floor(bytes))} B`;
}

export function sayWhatIsHappening(phase: UpdatePhase, version: string | null | undefined,
                                   progress: UpdateDownloadProgress | null | undefined, t: Translate): string | null {
  const which = version ?? "";
  if (phase === "installing") {
    if (!progress || progress.stage === "checking") {
      return t({ zh: `正在获取 ${which} 更新信息…`, en: `Fetching update information for ${which}…` });
    }
    if (progress.stage === "downloading") {
      const percent = downloadPercent(progress);
      const amount = progress.total_bytes ? `${size(progress.downloaded_bytes)} / ${size(progress.total_bytes)}`
        : size(progress.downloaded_bytes);
      const speed = progress.bytes_per_second > 0 ? ` · ${size(progress.bytes_per_second)}/s` : "";
      return t({ zh: `正在下载 ${which}`, en: `Downloading ${which}` })
        + ` · ${percent === null ? "" : `${percent}% · `}${amount}${speed}`;
    }
    if (progress.stage === "extracting") {
      return t({ zh: `下载完成，正在解压 ${which}…`, en: `Download complete. Extracting ${which}…` });
    }
    if (progress.stage === "verifying") {
      return t({ zh: `正在校验 ${which}…`, en: `Verifying ${which}…` });
    }
    return t({ zh: `正在准备安装 ${which}…`, en: `Preparing to install ${which}…` });
  }
  if (phase === "restarting") {
    // 没有版本号的重启是开发者模式那种（指了源码目录 / 撤了）：不是「完成更新」。
    if (!which) {
      return t({ zh: "即将重启，窗口会自动重新打开。", en: "Restarting; the window will reopen on its own." });
    }
    return t({ zh: `${which} 已就绪，即将重启以完成更新，窗口会自动重新打开。`,
               en: `${which} is ready. Restarting to finish the update; the window will reopen on its own.` });
  }
  return null;
}

/** 重启之后的第一屏：刚从哪一版升到哪一版。 */
export function sayItWasUpdated(from: string, to: string, t: Translate): string {
  return t({ zh: `已更新到 ${to}（原 ${from}）。`, en: `Updated to ${to} (was ${from}).` });
}
