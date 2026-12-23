import type { StorageDrive } from "../../lib/api";

export function projectDrive(path: string, drives?: StorageDrive[]) {
  const drive = /^[a-z]:[\\/]/i.exec(path.trim())?.[0].slice(0, 2).toUpperCase();
  return drives?.find((item) => item.drive === drive);
}

export function formatCapacity(value: number | null) {
  if (value === null) return "—";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let size = value;
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) { size /= 1024; unit += 1; }
  return `${size >= 10 || unit === 0 ? size.toFixed(0) : size.toFixed(1)} ${units[unit]}`;
}
