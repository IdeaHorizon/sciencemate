import {
  FILES_TAB_ID,
  MEMORY_TAB_ID,
  OUTPUTS_TAB_ID,
  PROGRESS_TAB_ID,
  RESEARCH_TAB_ID,
} from "../../../stores/workspace-panel.ts";

/**
 * 当前该显示哪个 Tab。
 *
 * 单拿出来是因为它有几个只在**边界**上才走到的分支：记着的那个标签被关掉了、
 * 这个页面根本没有研究进程栏、一个标签都没有。这些状态在界面上难复现，但
 * 走错的后果是"点了没反应"或者右栏空白。
 */
export function resolveActiveTab(
  activeTabId: string,
  {
    hasResearch,
    hasOutputs = false,
    hasFiles = false,
    hasProgress = false,
    hasMemory = false,
    fileIds,
  }: {
    hasResearch: boolean;
    hasOutputs?: boolean;
    hasFiles?: boolean;
    hasProgress?: boolean;
    hasMemory?: boolean;
    fileIds: readonly string[];
  },
): string {
  if (activeTabId === FILES_TAB_ID && hasFiles) return FILES_TAB_ID;
  if (activeTabId === OUTPUTS_TAB_ID && hasOutputs) return OUTPUTS_TAB_ID;
  if (activeTabId === PROGRESS_TAB_ID && hasProgress) return PROGRESS_TAB_ID;
  if (activeTabId === MEMORY_TAB_ID && hasMemory) return MEMORY_TAB_ID;
  if (activeTabId === RESEARCH_TAB_ID && hasResearch) return RESEARCH_TAB_ID;
  if (fileIds.includes(activeTabId)) return activeTabId;
  // 记着的标签属于别的项目、或者已经被关掉了。
  if (hasResearch) return RESEARCH_TAB_ID;
  if (hasOutputs) return OUTPUTS_TAB_ID;
  if (hasFiles) return FILES_TAB_ID;
  if (hasProgress) return PROGRESS_TAB_ID;
  if (hasMemory) return MEMORY_TAB_ID;
  return fileIds[0] ?? RESEARCH_TAB_ID;
}
