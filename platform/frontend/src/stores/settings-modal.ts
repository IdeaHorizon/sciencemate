"use client";

import { create } from "zustand";

export type SettingsSectionId =
  | "general"
  | "models"
  | "runtimes"
  | "research"
  | "knowledge"
  | "skills"
  | "usage"
  | "profile"
  | "about";

type SettingsModalStore = {
  open: boolean;
  section: SettingsSectionId;
  projectSettingsId: string | null;
  openSettings: (section?: SettingsSectionId) => void;
  setSection: (section: SettingsSectionId) => void;
  closeSettings: () => void;
  openProjectSettings: (projectId: string) => void;
  closeProjectSettings: () => void;
};

export const useSettingsModal = create<SettingsModalStore>((set) => ({
  open: false,
  section: "general",
  projectSettingsId: null,
  openSettings: (section) =>
    set((state) => ({
      open: true,
      section: section ?? state.section,
      projectSettingsId: null,
    })),
  setSection: (section) => set({ section }),
  closeSettings: () => set({ open: false }),
  openProjectSettings: (projectId) =>
    set({
      open: false,
      projectSettingsId: projectId,
    }),
  closeProjectSettings: () => set({ projectSettingsId: null }),
}));
