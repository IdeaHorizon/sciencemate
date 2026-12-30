import { useT } from "@/shared/i18n";

const labels = {
  recorded: { zh: "已记录，正在投递", en: "Recorded, sending" },
  delivered: { zh: "待本轮读取", en: "Waiting to be read" },
  awaiting_read: { zh: "等待下一步读取", en: "Waiting for the next step" },
  processing: { zh: "正在处理补充", en: "Processing input" },
  read: { zh: "本轮已读取", en: "Read by this turn" },
  unused: { zh: "本轮未处理，不会自动重发", en: "Not handled this turn. No automatic retry." },
  interrupted: { zh: "处理已中断", en: "Input interrupted" },
  failed: { zh: "处理失败", en: "Input failed" },
  unconfirmed: { zh: "处理结果待确认", en: "Processing outcome unconfirmed" },
};

export function InputReceipt({ status, onEdit }: {
  status?: string | null;
  onEdit?: () => void;
}) {
  const t = useT();
  if (!status || !Object.hasOwn(labels, status)) return null;
  return <div className="session-input-receipt" role="status">
    <small>{t(labels[status as keyof typeof labels])}</small>
    {["unused", "failed", "interrupted"].includes(status) && onEdit &&
      <button className="btn-secondary" type="button" onClick={onEdit}>
        {t({ zh: "放回输入框", en: "Edit message" })}
      </button>}
  </div>;
}
