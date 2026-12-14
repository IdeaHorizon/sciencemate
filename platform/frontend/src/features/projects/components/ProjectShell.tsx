"use client";

import { useIsMutating } from "@tanstack/react-query";
import { qk } from "@/lib/query/keys";
import { useSessionId } from "@/shared/routing/route-params";
import { useProjects } from "../hooks/useProjects";
import { ProjectHeaderProvider } from "./ProjectHeaderContext";
import { ProjectToolbar } from "./ProjectToolbar";
import { RemoteConnectionStatus } from "./RemoteConnectionStatus";

export function ProjectShell({ projectId, children }: { projectId: string; children: React.ReactNode }) {
  const projects = useProjects();
  const home = projects.data?.find((project) => project.id === projectId)?.home;
  const sessionId = useSessionId();
  const serverId = home?.kind === "remote" ? home.connection_id : "";
  const updating = useIsMutating({ mutationKey: qk.remoteUpdate(serverId) }) > 0;
  return (
    <ProjectHeaderProvider>
      <div className="project-shell" data-project-id={projectId}>
        {home?.kind === "remote" && <RemoteConnectionStatus key={serverId}
          projectId={projectId} serverId={serverId} name={home.name} sessionId={sessionId} updating={updating} />}
        <ProjectToolbar projectId={projectId} />
        {/* Keep the session and draft mounted, but don't send commands during a restart. */}
        <div className="project-shell-body" inert={!!sessionId && updating}>{children}</div>
      </div>
    </ProjectHeaderProvider>
  );
}
