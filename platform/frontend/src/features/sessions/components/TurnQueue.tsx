import { ListOrdered, Undo2 } from "lucide-react";
import { useT } from "@/shared/i18n";
import type { SessionMessage } from "../types";

export function TurnQueue({ items, actorId, onWithdraw, withdrawing, onInsert, inserting, waitingForInput, running, stopping }: {
  items: SessionMessage[];
  actorId?: string;
  onWithdraw: (item: SessionMessage) => void;
  withdrawing?: string | null;
  onInsert?: (item: SessionMessage) => void;
  inserting?: string | null;
  waitingForInput: boolean;
  running: boolean;
  stopping: boolean;
}) {
  const t = useT();
  if (!items.length) return null;
  const busy = Boolean(inserting || withdrawing);
  const status = stopping ? t({ zh: "停止后执行", en: "After stopping" })
    : items[0].routeRetry ? t({ zh: "模型暂不可用，自动重试中（第 {count} 次）", en: "Model unavailable. Retrying (attempt {count})" }, { count: items[0].routeRetry })
    : waitingForInput ? t({ zh: "等待你回答", en: "Waiting for your reply" })
    : running ? t({ zh: "本轮结束后依次执行", en: "After this turn" })
    : t({ zh: "等待启动", en: "Waiting to start" });
  return (
    <section className="turn-queue" aria-label={t({ zh: "消息队列", en: "Message queue" })}>
      <header role="status">
        <ListOrdered size={15} aria-hidden />
        <strong>{t({ zh: "队列 · {count}", en: "Queued · {count}" }, { count: items.length })}</strong>
        <span>{status}</span>
      </header>
      <ol>
        {items.map((item, index) => (
          <li key={item.id}>
            <span className="turn-queue-position">{index === 0
              ? t({ zh: "下一条", en: "Next" }) : index + 1}</span>
            <span className="turn-queue-text" title={item.content}>{item.content}</span>
            {actorId && item.actorUserId === actorId && item.commandId && (
              <>
                {onInsert && !item.routeRetry && (
                  <button type="button" disabled={busy} onClick={() => onInsert(item)}>
                    {inserting === item.id ? t({ zh: "插入中", en: "Sending" }) : t({ zh: "插入本轮", en: "Send now" })}
                  </button>
                )}
                <button type="button" disabled={busy} onClick={() => onWithdraw(item)}
                  title={t({ zh: "撤回并放回输入框", en: "Withdraw and return to the composer" })}>
                  <Undo2 size={13} aria-hidden />
                  {withdrawing === item.id ? t({ zh: "撤回中", en: "Withdrawing" }) : t({ zh: "撤回", en: "Withdraw" })}
                </button>
              </>
            )}
          </li>
        ))}
      </ol>
    </section>
  );
}
