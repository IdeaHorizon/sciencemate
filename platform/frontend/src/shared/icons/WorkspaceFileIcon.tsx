import { FileCode2, FileImage, FileText, Table2 } from "lucide-react";

export function WorkspaceFileIcon({ path, size = 14 }: { path: string; size?: number }) {
  const ext = path.split(".").pop()?.toLowerCase() ?? "";
  const Icon = ["csv", "tsv", "xls", "xlsx", "parquet"].includes(ext) ? Table2
    : ["svg", "png", "jpg", "jpeg", "gif", "webp"].includes(ext) ? FileImage
    : ["py", "r", "js", "ts", "ipynb", "sh", "json", "jl"].includes(ext) ? FileCode2
    : FileText;
  return <Icon size={size} aria-hidden="true" />;
}
