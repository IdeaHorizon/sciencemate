import { useT } from "@/shared/i18n";

const labels = {
  recorded: { zh: "已记录，正在投递", en: "Recorded, sending" },
  queued: { zh: "已排到下一轮", en: "Queued for the next turn" },
  delivered: { zh: "待本轮读取", en: "Waiting to be read" },
  awaiting_read: { zh: "等待下一步读取", en: "Waiting for the next step" },
  processing: { zh: "正在处理补充", en: "Processing input" },
  read: { zh: "本轮已读取", en: "Read by this turn" },
  unused: { zh: "本轮未采用", en: "Unused by this turn" },
  interrupted: { zh: "处理已中断", en: "Input interrupted" },
  failed: { zh: "处理失败", en: "Input failed" },
  withdrawn: { zh: "已撤回", en: "Withdrawn" },
  unconfirmed: { zh: "处理结果待确认", en: "Processing outcome unconfirmed" },
};

export function InputReceipt({ status, onWithdraw, onEdit }: {
  status?: string | null;
  onWithdraw?: () => void;
  onEdit?: () => void;
}) {
  const t = useT();
  if (!status || !Object.hasOwn(labels, status)) return null;
  return <div className="session-input-receipt" role="status">
    <small>{t(labels[status as keyof typeof labels])}</small>
    {status === "queued" && onWithdraw && <button className="btn-secondary" type="button" onClick={onWithdraw}>
      {t({ zh: "撤回", en: "Withdraw" })}
    </button>}
    {["unused", "withdrawn", "failed", "interrupted"].includes(status) && onEdit &&
      <button className="btn-secondary" type="button" onClick={onEdit}>
        {t({ zh: "放回输入框", en: "Edit message" })}
      </button>}
  </div>;
}
