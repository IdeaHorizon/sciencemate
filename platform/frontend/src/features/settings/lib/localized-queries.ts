// These queries contain server-translated text or titles added by a localized adapter.
// Version numbers, project indexes, raw files and settings do not depend on the language.
export function hasLocalizedContent(key: readonly unknown[], data: unknown): boolean {
  switch (key[0]) {
    case "settings":
      return key[1] === "model-roles" || key[1] === "model-backends";
    case "remote-servers":
    case "organisation":
      return key[2] === "model-roles" || key[2] === "models" || key[2] === "server-update";
    case "sessions":
      // Navigation carries translated execution labels, but an empty list has no labels.
      if (key.length === 3) return !Array.isArray(data) || data.length > 0;
      return key.length === 4 || key[3] === "messages" || key[3] === "environment";
    case "projects":
      return key[2] === "catalog" || key[2] === "records" || key[2] === "records-history";
    case "sidebar":
    case "skills":
    case "skill":
    case "run":
    case "runs":
    case "feed":
    case "remote-availability":
      return true;
    default:
      return false;
  }
}
