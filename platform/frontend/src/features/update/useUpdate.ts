"use client";

import { useCallback, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { qk } from "@/lib/query/keys";
import { useLanguage } from "@/shared/i18n";

import { api, type UpdateStatus, type UpdateDownloadProgress } from "@/lib/api";

/**
 * 自更新的那三步 —— 查、装、重启 —— **一份**。
 *
 * 横幅（`UpdateBanner`）和关于页（`AboutSettingsPage`）都要它。各写一份的话，
 * 两处会各自演化：比如后端加了「这次更新换不了壳、要重装」那种情况，横幅认了、
 * 关于页没认，而两边看起来都对。
 *
 * ## 错误在这里**存着**，显不显示由调用方决定
 *
 * 同一个失败在两处的含义不一样：
 * - 横幅是**提醒**。打不到更新源（离线、源不可达、这是源码 checkout）时它一个字
 *   都不该显示 —— 在界面上留一条红，是把「你什么都不用做」说成「出事了」。
 * - 关于页是**回答**。人按了「检查更新」，那就欠他一句话：查到了什么，或者为什么
 *   没查到。这时候静默等于[[feedback_absent_check_looks_like_passed_check]]：
 *   「没检查」和「检查过了没有新版本」长得一模一样。
 *
 * 所以 `check()` 不抛，把失败记在 `problem` 里；横幅不看它，关于页看。
 */
export type UpdatePhase = "idle" | "checking" | "installing" | "restarting" | "failed";

/**
 * 下好、验过之后，先把「即将重启，窗口会自动回来」停在屏幕上这么久，再真去重启。
 * 以前装完立刻重启：那句话只停 1 ms 窗口就被换掉，人看到的是一次没头没尾的刷新。
 */
export const RESTART_NOTICE_MS = 2000;

const wait = (ms: number) => new Promise<void>((resolve) => { setTimeout(resolve, ms); });

export function useUpdate(options?: { checkOnMount?: boolean }) {
  const cache = useQueryClient();
  const language = useLanguage();
  // The banner and About share one check. Only the last subscriber aborts it on unmount.
  const { data: status = null, dataUpdatedAt, error, refetch } = useQuery({
    queryKey: qk.updateStatus(language),
    queryFn: ({ signal }) => api.getUpdateStatus(signal),
    enabled: options?.checkOnMount ?? true,
    staleTime: 60_000,
    retry: false,
  });
  const [phase, setPhase] = useState<UpdatePhase>("idle");
  const [actionError, setProblem] = useState<string | null>(null);
  const problem = actionError ?? (phase === "idle" ? error?.message : null) ?? null;
  const lastChecked = dataUpdatedAt ? new Date(dataUpdatedAt) : null;
  const [progress, setProgress] = useState<UpdateDownloadProgress | null>(null);

  const check = useCallback(async (): Promise<UpdateStatus | null> => {
    setPhase("checking");
    setProblem(null);
    try {
      // A connection change can affect cached answers for other languages.
      cache.removeQueries({ queryKey: qk.updateChecks(), type: "inactive" });
      const next = await refetch({ throwOnError: true });
      setPhase("idle");
      return next.data ?? null;
    } catch (error) {
      setProblem(error instanceof Error ? error.message : String(error));
      setPhase("idle");
      return null;
    }
  }, [cache, refetch]);

  /** 下载、验证、暂存，然后重启。装完才重启，顺序反过来就是重启到同一个旧版本。 */
  const install = useCallback(async (fallbackMessage: string) => {
    setPhase("installing");
    setProgress(null);
    setProblem(null);
    try {
      const staged = await api.installUpdate(setProgress);
      await cache.cancelQueries({ queryKey: qk.updateChecks() });
      cache.removeQueries({ queryKey: qk.updateChecks(), type: "inactive" });
      cache.setQueryData(qk.updateStatus(language), staged);
      if (!staged.staged_version) {
        setPhase("failed");
        setProblem(staged.error ?? fallbackMessage);
        return;
      }
      setPhase("restarting");
      await wait(RESTART_NOTICE_MS);
      await api.restartForUpdate();
    } catch (error) {
      setPhase("failed");
      setProblem(error instanceof Error ? error.message : String(error));
    }
  }, [cache, language]);

  /** 人看到「已更新到 X」了：后端记下，之后不再提。失败不打扰人 —— 下次启动再说一次而已。 */
  const acknowledge = useCallback(async () => {
    cache.setQueriesData<UpdateStatus>({ queryKey: qk.updateChecks() },
      current => current ? { ...current, just_updated: null } : current);
    try {
      await api.acknowledgeUpdate();
      await refetch();
    } catch {
      // 记不下也不要紧：最坏是下次打开再提示一次。
    }
  }, [cache, refetch]);

  const restart = useCallback(async () => {
    setPhase("restarting");
    setProblem(null);
    try {
      await wait(RESTART_NOTICE_MS);
      await api.restartForUpdate();
    } catch (error) {
      setPhase("failed");
      setProblem(error instanceof Error ? error.message : String(error));
    }
  }, []);

  return { status, phase, problem, lastChecked, progress, check, install, restart, acknowledge };
}
