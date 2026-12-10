"use client";

import { createContext, useContext, useMemo, useState } from "react";

type ProjectHeaderSlot = {
  host: HTMLElement | null;
  hasSessionHeader: boolean;
  setHost: (node: HTMLElement | null) => void;
  setHasSessionHeader: (active: boolean) => void;
};

const ProjectHeaderContext = createContext<ProjectHeaderSlot | null>(null);

export function ProjectHeaderProvider({ children }: { children: React.ReactNode }) {
  const [host, setHost] = useState<HTMLElement | null>(null);
  const [hasSessionHeader, setHasSessionHeader] = useState(false);

  const value = useMemo<ProjectHeaderSlot>(
    () => ({ host, hasSessionHeader, setHost, setHasSessionHeader }),
    [host, hasSessionHeader],
  );

  return (
    <ProjectHeaderContext.Provider value={value}>
      {children}
    </ProjectHeaderContext.Provider>
  );
}

export function useProjectHeaderSlot() {
  return useContext(ProjectHeaderContext);
}
