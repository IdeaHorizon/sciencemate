export function scienceGoalPath(projectId: string, sessionId: string) {
  return `${projectSessionsCollectionPath(projectId)}/${encodeURIComponent(sessionId)}/science-goal`;
}

export function projectSessionsCollectionPath(
  projectId: string,
  options: { includeArchived?: boolean; navigation?: boolean } = {},
) {
  const path = `/projects/${encodeURIComponent(projectId)}/sessions`;
  const query = new URLSearchParams();
  if (options.includeArchived) query.set("includeArchived", "true");
  if (options.navigation) query.set("view", "navigation");
  return query.size ? `${path}?${query}` : path;
}
