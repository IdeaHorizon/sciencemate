type FilePaste = {
  clipboardData: {
    files: ArrayLike<File>;
    items: ArrayLike<Pick<DataTransferItem, "kind" | "getAsFile">>;
    types: readonly string[];
  };
  preventDefault(): void;
};

/** null leaves text paste alone. An empty array means the clipboard advertised
 * files but the web view couldn't supply them. Never interpret text as a path. */
export function takeFilePaste(event: FilePaste): File[] | null {
  const data = event.clipboardData;
  // FileList and items normally describe the same batch. Read only one copy,
  // synchronously, while the paste gesture still grants access.
  const files = Array.from(data.files ?? []);
  const items = files.length ? [] : Array.from(data.items ?? []).filter(item => item.kind === "file");
  if (!files.length && !items.length && !data.types?.includes("Files")) return null;
  event.preventDefault();
  for (const item of items) {
    const file = item.getAsFile();
    if (!file) return [];
    files.push(file);
  }
  return files.map((file, index) => {
    if (file.name) return file;
    const ext = /^image\/(png|jpeg|webp|gif)$/i.exec(file.type)?.[1] ?? "bin";
    return new File([file], `pasted-${Date.now()}-${index + 1}.${ext}`, { type: file.type });
  });
}
