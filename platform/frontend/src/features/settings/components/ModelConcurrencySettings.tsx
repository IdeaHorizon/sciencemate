"use client";

import { useId, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import type { ModelBackend, ModelConcurrency } from "@/lib/api";
import { useLanguage, useT } from "@/shared/i18n";
import { pushError } from "@/stores/notification";
import { modelConcurrencyGroups } from "../lib/model-backend-presentation";

type Props = {
  backends: ModelBackend[];
  save: (id: string, capacity: number | null) => Promise<ModelConcurrency>;
  queryKey: readonly unknown[];
};

function endpointLabel(endpoint: string) {
  try {
    const url = new URL(endpoint);
    return url.host + url.pathname.replace(/\/$/, "");
  } catch {
    return "";
  }
}

function LimitRow({ group, save, queryKey }: Omit<Props, "backends"> & {
  group: ReturnType<typeof modelConcurrencyGroups>[number];
}) {
  const t = useT();
  const lang = useLanguage();
  const inputId = useId();
  const queryClient = useQueryClient();
  const [draft, setDraft] = useState<string | null>(null);
  const { id, names, limit } = group;
  const title = names.join(lang === "zh" ? "、" : ", ");
  const value = draft ?? (limit.capacity ? String(limit.capacity) : "");
  const n = Number(value);
  const valid = Number.isInteger(n) && n >= 1 && n <= 128;
  const unlimited = t({ zh: "不限", en: "Unlimited" });
  const fallback = limit.fallback || unlimited;
  const update = useMutation({
    mutationFn: (capacity: number | null) => save(id, capacity),
    onError: (error) => pushError(error.message || t({ zh: "并发上限保存失败。", en: "Could not save the limit." })),
    onSuccess: async (saved) => {
      queryClient.setQueryData<ModelBackend[]>(queryKey, (items) => items?.map((item) =>
        item.concurrency?.endpoint === saved.endpoint ? { ...item, concurrency: saved } : item
      ));
      setDraft(null);
      await queryClient.invalidateQueries({ queryKey });
    },
  });
  const origin = limit.source === "endpoint"
    ? t({ zh: "自定义", en: "Custom" })
    : limit.source === "runtime"
      ? t({ zh: "环境配置", en: "Environment" })
      : t({ zh: "默认", en: "Default" });

  return (
    <form className="settings-row model-limit-row" onSubmit={(event) => {
      event.preventDefault();
      if (valid && n !== limit.capacity && !update.isPending) update.mutate(n);
    }}>
      <span>
        <label htmlFor={inputId}><strong>{title}</strong></label>
        <small>{[endpointLabel(limit.endpoint), origin + " " + (limit.capacity || unlimited)].filter(Boolean).join(" · ")}</small>
      </span>
      <div className="model-limit-controls">
        <input
          id={inputId} type="number" min={1} max={128} step={1} required
          aria-label={t({ zh: "{name} 的并发上限", en: "Concurrency limit for {name}" }, { name: title })}
          value={value} placeholder={unlimited} disabled={update.isPending}
          aria-invalid={draft !== null && !valid}
          onChange={(event) => setDraft(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Escape" && draft !== null) {
              event.preventDefault();
              setDraft(null);
            }
          }}
        />
        <button className="settings-primary-action" type="submit" disabled={update.isPending || !valid || n === limit.capacity}>
          {t({ zh: "保存", en: "Save" })}
        </button>
        <button type="button" className="settings-secondary-action"
          disabled={update.isPending || (limit.source !== "endpoint" && draft === null)}
          onClick={() => {
            if (limit.source === "endpoint") update.mutate(null);
            else setDraft(null);
          }}>
          {t({ zh: "恢复默认（{n}）", en: "Reset ({n})" }, { n: fallback })}
        </button>
      </div>
      {draft !== null && !valid && <small role="alert">{t({ zh: "请输入 1 到 128 之间的整数。", en: "Enter a whole number from 1 to 128." })}</small>}
    </form>
  );
}

export function ModelConcurrencySettings({ backends, save, queryKey }: Props) {
  const t = useT();
  const groups = modelConcurrencyGroups(backends);
  if (!groups.length) return null;
  return (
    <section className="settings-compact-section">
      <div className="settings-compact-heading">
        <div>
          <h2>{t({ zh: "模型并发上限", en: "Model concurrency limits" })}</h2>
          <p>{t({
            zh: "设置每个服务地址可同时处理的请求数（1–128）。所有会话共享上限，保存后立即生效，不中断已有请求。",
            en: "Set the maximum number of simultaneous requests (1–128) across all models and sessions at each endpoint. Changes take effect immediately without interrupting running requests.",
          })}</p>
        </div>
      </div>
      <div className="settings-row-group">
        {groups.map((group) => <LimitRow key={group.limit.endpoint} group={group} save={save} queryKey={queryKey} />)}
      </div>
    </section>
  );
}
