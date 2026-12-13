"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { qk } from "@/lib/query/keys";
import { pushError } from "@/stores/notification";
import { updateScienceGoal } from "../api/session-repository";
import { canManageScienceGoal, type ScienceGoalPatch } from "../lib/science-goal";
import type { ResearchSession } from "../types";

export function useScienceGoal(projectId: string, sessionId: string, session?: ResearchSession) {
  const client = useQueryClient();
  const queryKey = qk.session(projectId, sessionId);
  const mutation = useMutation({
    mutationFn: (patch: ScienceGoalPatch) => updateScienceGoal(projectId, sessionId, patch),
    onSuccess: async (goal) => {
      // A poll begun before the PATCH may still carry the previous switch position.
      await client.cancelQueries({ queryKey, exact: true });
      client.setQueryData<ResearchSession>(queryKey, (current) => {
        if (!current || (current.scienceGoal?.revision ?? 0) > goal.revision) return current;
        return { ...current, scienceGoal: goal };
      });
    },
    onError: (error) => pushError(error.message),
    // A concurrent edit, lease change or lost response also needs a fresh server read.
    onSettled: () => { void client.invalidateQueries({ queryKey, exact: true }); },
  });
  if (!session?.scienceGoal || session.source !== "canonical") return null;
  return {
    goal: session.scienceGoal,
    canManage: canManageScienceGoal(session),
    busy: mutation.isPending,
    error: mutation.error?.message,
    update: mutation.mutate,
  };
}

export type ScienceGoalControls = NonNullable<ReturnType<typeof useScienceGoal>>;
