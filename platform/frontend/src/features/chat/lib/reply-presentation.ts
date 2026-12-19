import { workspaceTargetOf } from "../../file-preview/lib/workspace-target.ts";

// Older workers appended several batches to the same reply. Only split
// recognized trailing blocks. Never infer attachments from prose or tables.
const FILE_HEADER = /^(?:\*\*主要文件\*\*|已登记文件（框架记录，不表示科学审读通过）：|实际稿件文件（文件可用不表示科学审读或投稿通过）：)$/;
const REVIEW = /^.+ v\d+ · (?:未查到同版独审意见|已有同版独审意见(?:，部分范围未核查)?|独审留下了阶段记录，尚未提交最终意见|无法核实同版独审状态)$/;
const NOTE = /^(?:主稿登记核对：已保存工作 PDF，|文件版本观察：\n- |框架记录：部分链接仍指向运行缓存，|(?:⚠️ )?\*\*文件改动核对\*\*（你要求不修改文件）：|\*\*科学增强\*\*　)/;
const LEGACY_GOAL = /^(?:科学增强已完成本版投稿前核验。未对外投稿。|本次(?:研究时限已到|续轮已达上限)，尚未完成投稿前核验。|本次执行未能继续，研究目标暂未达成。|存在未确认的执行结果，核对原作业前不会重复提交。)$/;

type FileRow = { path: string; link: string; note: string };

function fileRows(block: string): FileRow[] | undefined {
  const [header, ...rows] = block.split(/\r?\n/);
  if (!FILE_HEADER.test(header) || !rows.length) return;
  const files: FileRow[] = [];
  for (const row of rows) {
    const match = /^- (\[([^\]]+)\]\(([^()]+)\))(?:（([^）]+)）)?$/.exec(row);
    if (!match || !workspaceTargetOf(match[3]) || match[3].split("/").at(-1) !== match[2]) return;
    files.push({ path: match[3], link: match[1], note: match[4] ?? "" });
  }
  return files;
}

export function replyPresentation(text: string) {
  const notes: string[] = [];
  const files: FileRow[] = [];
  const blocks = text.trimEnd().split(/\r?\n(?:\r?\n)+/);
  let end = text.length;
  for (let i = blocks.length - 1; i > 0; --i) {
    const block = blocks[i];
    const rows = fileRows(block);
    if (rows) files.unshift(...rows);
    else if (REVIEW.test(block) || NOTE.test(block) || LEGACY_GOAL.test(block)) notes.unshift(block);
    else break;
    end = text.lastIndexOf(block, end - 1);
  }
  const body = end === text.length ? text : text.slice(0, end).trimEnd();
  const unique = [...new Map(files.map(file => [file.path, file])).values()];
  // Prefer a readable document and its archive over metadata. Keep version
  // warnings next to their own file, even when two paths have the same label.
  const documents = unique.filter(file => /\.(pdf|zip)$/i.test(file.path));
  const primary = (documents.length ? documents : unique).slice(0, 2);
  const more = unique.filter(file => !primary.includes(file));
  const seen = new Set(notes);
  const links = primary.map(file => {
    if (!file.note) return file.link;
    if (/尚未核实同版/.test(file.note)) return `${file.link}（${file.note}）`;
    // Legacy workers stamped the same author stage and review on every file.
    const label = file.note.split("，").filter(part =>
      !notes.some(line => REVIEW.test(line) && line.includes(part))).join("，");
    if (label && !(/^作者标记 ready$/.test(label) && more.some(row => row.note === file.note))) {
      seen.add(label);
    }
    return file.link;
  });
  return {
    body,
    links: links.join(" · "),
    notes: [...seen].join("\n\n"),
    more: more.map(file => `- ${file.link}${file.note ? `（${file.note}）` : ""}`),
  };
}
