"use client";

/**
 * 模型连接与模型角色 —— 本机（「设置 → 模型与密钥」）和一个组织（「组织 → 设置 → 模型」）
 * 共用这一块。
 *
 * 两处问的是同一件事（这些会话用哪个模型、那些连接好不好），差别只在**问谁**和**谁能改**：
 * 本机问本机后端；组织问那个组织的服务器（每一问点名那条连接，`proApi.organisation(id).models`）。
 * 组织项目跑在服务器上、用服务器上的模型 —— 本机配的模型和它无关。所以这一块不按页面抄
 * 两份：抄两份就是两份各自演化的表单，而分叉不报错（`RFC_ORGANISATION_PAGE_20260923` E 批）。
 */

import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { KeyRound, LockKeyhole, Plus, X } from "lucide-react";
import {
  type ModelBackend,
  type ModelProbe,
  type ModelConcurrency,
  type ModelRole,
  type SaveModelBackendRequest,
} from "@/lib/api";
import { modelBackendScopeLabel } from "@/features/settings/lib/model-actions";
import { inferenceSummary, probeFreshness, probeSummary } from "@/features/settings/lib/probe-freshness";
import { deduplicateModelBackends, modelBackendDisplayName, modelBackendModelLabel , modelBackendStatusLabel } from "@/features/settings/lib/model-backend-presentation";
import { credentialIsOptional, providerNeedsBaseUrl, providerOptions } from "@/features/settings/lib/model-providers";
import { backendsForRole, hasEditableBackend, roleAssignmentHint } from "@/features/settings/lib/model-roles";
import { Button, Skeleton, cn } from "@/shared/ui";
import { ModelConcurrencySettings } from "./ModelConcurrencySettings";
import { pushError } from "@/stores/notification";
import { useT, useLanguage, say, type Language } from "@/shared/i18n";

// 表单里这一项是**字符串**（输入框的原生形态，空串 = 没填）；提交时才转成
// 数字。直接用 number 会逼出一个"0 还是没填"的歧义，而这个数决定何时压缩。
type BackendForm = Omit<SaveModelBackendRequest, "context_window_tokens"> & {
  id?: string;
  context_window_tokens: string;
  roles: string[];
  /** 服务器上**现在**存着凭据吗。只用来决定 key 那一栏该说什么话 —— 编辑一条
      从没存过凭据的连接时，"留空以保留已存凭据"是一句假话。 */
  has_api_key: boolean;
};

const EMPTY_FORM: BackendForm = {
  provider: "",
  display_name: "",
  model: "",
  base_url: "",
  api_key: "",
  context_window_tokens: "",
  // 绝大多数连接就是主模型。默认勾上 reasoning，但**可以取消** —— 一条
  // 专门用来审图的连接不该被迫也当主模型。
  roles: ["reasoning"],
  has_api_key: false,
};

// 纯函数收 t，不自己够 hook —— 见 shared/i18n/useT.ts 的「纯函数不许用它」。
function managementLabel(backend: ModelBackend, lang: Language) {
  if (backend.inherited_from_desktop) {
    return say({ zh: "沿用 App 的模型设置", en: "Using app model settings" }, lang);
  }
  if (backend.provided_by) {
    return say({ zh: "来源：{name}", en: "From {name}" }, lang).replace("{name}", backend.provided_by.organisation_name);
  }
  if (backend.provider === "demo" || backend.provider === "local_demo") return say({ zh: "本地演示", en: "Local demonstration" }, lang);
  return modelBackendScopeLabel(backend.scope, lang);
}



function ConnectionDialog({
  form,
  saving,
  scopeLabel,
  roleCatalog,
  onChange,
  onClose,
  onSave,
}: {
  form: BackendForm;
  saving: boolean;
  /** 这条连接会落在哪个 scope —— 后端按角色定，人在存之前有权知道。 */
  scopeLabel: string;
  /** 角色目录（来自 API）。空 = 目录读不到，那时不渲染这一段而不是渲染空框。 */
  roleCatalog: ModelRole[];
  onChange: (form: BackendForm) => void;
  onClose: () => void;
  onSave: () => void;
}) {
  const t = useT();
  const lang = useLanguage();
  const options = providerOptions(form.provider, lang);
  const needsBaseUrl = providerNeedsBaseUrl(form.provider);
  // 「保留已存凭据」只有在**真的存着**的时候才成立。
  const keptCredential = Boolean(form.id && form.has_api_key);
  return (
    <div className="settings-dialog-backdrop" role="presentation" onMouseDown={onClose}>
      <section
        className="settings-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="connection-dialog-title"
        onMouseDown={(event) => event.stopPropagation()}
      >
        <header>
          <div><h2 id="connection-dialog-title">{form.id ? t({ zh: "编辑连接", en: "Edit connection" }) : t({ zh: "添加模型连接", en: "Add model connection" })}</h2><p>{form.id ? t({ zh: "密钥保存后不会再显示。", en: "Keys are not shown again after saving." }) : t({ zh: `保存为${scopeLabel}，保存后即可使用。密钥保存后不会再显示。`, en: `Saved as ${scopeLabel} and ready to use. Keys are not shown again after saving.` })}</p></div>
          <button type="button" onClick={onClose} aria-label={t({ zh: "关闭模型连接对话框", en: "Close model connection dialog" })}><X size={16} /></button>
        </header>
        <form onSubmit={(event) => { event.preventDefault(); onSave(); }}>
          <div className="settings-dialog-fields">
            <label><span>{t({ zh: "显示名称", en: "Display name" })}</span><input required value={form.display_name} onChange={(event) => onChange({ ...form, display_name: event.target.value })} /></label>
            {/* 自由输入框的时候，"合法取值"只在存完之后以一个状态词的形式
                出现（unsupported_by_harness）—— 连接建出来了、看着是好的、
                就是永远跑不了。词表进控件。 */}
            <label>
              <span>{t({ zh: "厂商", en: "Provider" })}</span>
              <select required value={form.provider} disabled={Boolean(form.id)} onChange={(event) => onChange({ ...form, provider: event.target.value })}>
                <option value="" disabled>{t({ zh: "选一个厂商", en: "Select a provider" })}</option>
                {options.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
              </select>
            </label>
            <label><span>{t({ zh: "模型", en: "Model" })}</span><input required value={form.model} onChange={(event) => onChange({ ...form, model: event.target.value, context_window_tokens: "" })} /></label>
            <label>
              <span>{t({ zh: "接口地址", en: "Base URL" })}</span>
              <input
                required={needsBaseUrl}
                value={form.base_url}
                onChange={(event) => onChange({ ...form, base_url: event.target.value, context_window_tokens: "" })}
                placeholder={needsBaseUrl ? "https://host/v1" : t({ zh: "使用厂商官方地址时可不填", en: "Optional when using the provider's official address" })}
              />
              {needsBaseUrl && <small>{t({ zh: "OpenAI 兼容接口，以 /v1 结尾。", en: "An OpenAI-compatible endpoint, ending in /v1." })}</small>}
            </label>
            <label>
              <span>{t({ zh: "上下文窗口（tokens）", en: "Context window (tokens)" })}</span>
              <input
                type="number" min={8000} max={2000000} step={1}
                value={form.context_window_tokens}
                onChange={(event) => onChange({ ...form, context_window_tokens: event.target.value })}
                placeholder={t({ zh: "留空自动识别，默认目标 1000000", en: "Auto-detect (target 1000000)" })}
              />
              <small>{t({ zh: "自动识别失败时，未知模型按 256000 处理。可填写实际部署的上限，服务端报告的更小上限优先。", en: "Unknown models fall back to 256000 tokens. Enter the deployment limit to override it. A lower server limit takes precedence." })}</small>
            </label>
            {/* 角色授权。没有这一段，一条连接永远只能当主模型 —— 审图 VLM
                在界面上就是不存在的（2026-08-22 的实际状态）。 */}
            {roleCatalog.length > 0 && (
              <fieldset className="settings-dialog-wide settings-role-fieldset">
                <legend>{t({ zh: "这条连接可以承担哪些角色", en: "Roles this connection may serve" })}</legend>
                {roleCatalog.map((role) => (
                  <label key={role.id} className="settings-role-checkbox">
                    <input
                      type="checkbox"
                      checked={form.roles.includes(role.id)}
                      onChange={(event) =>
                        onChange({
                          ...form,
                          roles: event.target.checked
                            ? [...form.roles, role.id]
                            : form.roles.filter((item) => item !== role.id),
                        })
                      }
                    />
                    <span>
                      {role.title}
                      {role.modality === "vision" && ` · ${t({ zh: "需要支持图片", en: "needs image support" })}`}
                    </span>
                  </label>
                ))}
                <small>
                  {t({
                    zh: "保存时会实际测试一次；需要图片的工作会用一张测试图检查模型是否支持。",
                    en: "Saving runs a real test. Work that needs images is checked with a test image.",
                  })}
                </small>
              </fieldset>
            )}
            {/* 这一栏曾经只问"是不是在编辑"：编辑一条**从没存过凭据**的连接时，
                placeholder 照样写"留空以保留已存凭据" —— 于是人照着留空，而那条
                连接一直没有凭据（2026-09-15 yuankk 就是这么卡住的）。现在按三个
                真实局面分三句话说，其中一句是"自建端点本来就可以不填"。 */}
            <label className="settings-dialog-wide">
              <span>{keptCredential
                ? t({ zh: "新的 API 密钥", en: "New API key" })
                : t({ zh: "API 密钥", en: "API key" })}</span>
              <input
                type="password"
                autoComplete="new-password"
                value={form.api_key ?? ""}
                onChange={(event) => onChange({ ...form, api_key: event.target.value })}
                placeholder={
                  keptCredential
                    ? t({ zh: "留空则保留已保存的密钥", en: "Leave blank to keep the saved key" })
                    : credentialIsOptional(form.base_url)
                      ? t({ zh: "自建服务不需要密钥时可留空", en: "Leave blank if your service needs no key" })
                      : t({ zh: "输入 API 密钥", en: "Enter the API key" })
                }
              />
              {!keptCredential && credentialIsOptional(form.base_url) && (
                <small>
                  {t({
                    zh: "自建服务（vLLM、SGLang、Ollama 等）通常不需要密钥，可以留空。保存时会测试一次连接，需要密钥的话会提示你。",
                    en: "Self-hosted services (vLLM, SGLang, Ollama and so on) usually need no key, so you can leave this blank. Saving tests the connection once and tells you if a key is needed.",
                  })}
                </small>
              )}
            </label>
          </div>
          <footer><Button type="button" size="sm" variant="ghost" onClick={onClose}>{t({ zh: "取消", en: "Cancel" })}</Button><Button type="submit" size="sm" variant="primary" loading={saving}>{t({ zh: "保存连接", en: "Save connection" })}</Button></footer>
        </form>
      </section>
    </div>
  );
}

/** 这一块要的全部动作 —— 本机和组织各给一份，形状相同。 */
export type ModelsClient = {
  list: () => Promise<ModelBackend[]>;
  save: (data: SaveModelBackendRequest, id?: string) => Promise<unknown>;
  remove: (id: string) => Promise<unknown>;
  probe: (id: string) => Promise<ModelProbe>;
  setEnabled: (id: string, isEnabled: boolean) => Promise<unknown>;
  setConcurrency?: (id: string, capacity: number | null) => Promise<ModelConcurrency>;
  roles: () => Promise<ModelRole[]>;
  setResearchFallback?: (id: string | null) => Promise<unknown>;
  setRoleDefault: (id: string, role: string) => Promise<unknown>;
};

export function ModelConnections({ client, keys, canSelect, canAdd, newConnectionScope, showRoles = true }: {
  client: ModelsClient;
  /** 两份缓存的键。组织那份带着连接 id —— 切组织时不许摆上一个组织的连接。 */
  keys: { backends: readonly unknown[]; roles: readonly unknown[] };
  /** 能不能给自己挑模型（每个角色用哪条）。 */
  canSelect: boolean;
  /** 能不能加连接。本机：谁都能加自己的；组织：只有管理员（成员的密钥不该存在别人管的服务器上）。 */
  canAdd: boolean;
  /** 新建的连接会落在哪个 scope —— 后端按身份定（管理员→组织、其余→个人），人在存之前有权知道。 */
  newConnectionScope: string;
  /**
   * 画不画「模型角色」那一段。组织页上不画：组织**提供**模型，每个人在自己的「设置 → 模型与
   * 密钥」里挑 —— 在组织页上再摆一套角色槽，就把组织做成了又一个要配模型的地方（wangd 2026-09-24）。
   */
  showRoles?: boolean;
}) {
  const t = useT();
  const lang = useLanguage();
  const queryClient = useQueryClient();
  const [editing, setEditing] = useState<BackendForm | null>(null);

  const backends = useQuery({
    queryKey: keys.backends,
    queryFn: () => client.list(),
  });

  const save = useMutation({
    mutationFn: (form: BackendForm) => {
      const { id, ...data } = form;
      const window = data.context_window_tokens.trim();
      return client.save({
        ...data,
        api_key: data.api_key?.trim() || undefined,
        // 留空 → null：显式告诉后端"用平台默认"，而不是悄悄不带这个字段
        // （不带 = 保持原值，改不回默认）。
        context_window_tokens: window ? Number(window) : null,
      }, id);
    },
    onSuccess: async () => {
      // 角色授权可能变了 —— 两份缓存一起失效。只刷连接列表的话，角色那一段
      // 会继续显示改动之前的绑定，而它看起来完全正常。
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: keys.backends }),
        queryClient.invalidateQueries({ queryKey: keys.roles }),
      ]);
      setEditing(null);
    },
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "保存失败", en: "Model connection could not be saved" })),
  });

  const remove = useMutation({
    mutationFn: (backend: ModelBackend) => client.remove(backend.id),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: keys.backends });
    },
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "删除失败", en: "Model connection could not be removed" })),
  });

  // 手动探活。看得见就能点 —— 研究员改不了机构那条连接，但"它现在还能不能
  // 用"正是他要判断的事。后端有 60 秒冷却，`probed_now=false` 就说明这次拿的
  // 是冷却期内的旧观测，得如实说，不能假装刚测过。
  const [results, setResults] = useState<Record<string, ModelProbe>>({});
  const probe = useMutation({
    mutationFn: (backend: ModelBackend) => client.probe(backend.id),
    onSuccess: async (result) => {
      setResults((previous) => ({ ...previous, [result.id]: result }));
      await queryClient.invalidateQueries({ queryKey: keys.backends });
    },
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "连接测试失败", en: "Connection could not be tested" })),
  });

  // 禁用比删除温和：坏掉的连接先关掉，已建好的会话不受影响（它们记着自己
  // 当时用的模型）。字段和 PUT 后端一直都有，从前只是列表不投影它。
  const toggleEnabled = useMutation({
    mutationFn: (backend: ModelBackend) => client.setEnabled(backend.id, backend.is_enabled === false),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: keys.backends });
    },
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "切换失败", en: "Connection could not be switched" })),
  });

  // 角色目录 + 当下绑定。前端不枚举角色，这份返回是唯一来源。
  const roles = useQuery({ queryKey: keys.roles, queryFn: () => client.roles() });

  // 指派一个角色。主模型走的是同一条路（role="reasoning"）—— 从前它有自己
  // 的端点和自己的 mutation，于是"设默认"这件事在代码里有两份实现。
  const setRoleDefault = useMutation({
    mutationFn: ({ backend, role }: { backend: ModelBackend; role: string }) =>
      client.setRoleDefault(backend.id, role),
    onSuccess: async () => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: keys.backends }),
        queryClient.invalidateQueries({ queryKey: keys.roles }),
      ]);
    },
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "保存失败", en: "Role assignment could not be updated" })),
  });

  const setResearchFallback = useMutation({
    mutationFn: (id: string | null) => client.setResearchFallback!(id),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: keys.roles }),
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "无法保存备用模型", en: "Could not save the fallback model" })),
  });
  const visibleBackends = useMemo(() => deduplicateModelBackends(backends.data ?? []), [backends.data]);
  const sharedBackendCount = useMemo(() => visibleBackends.filter((backend) => !backend.editable).length, [visibleBackends]);

  const editBackend = (backend: ModelBackend) => setEditing({
    id: backend.id,
    provider: backend.provider,
    display_name: backend.display_name,
    model: backend.model,
    base_url: backend.base_url ?? "",
    context_window_tokens: String(("registered_window_tokens" in backend
      ? backend.registered_window_tokens : backend.context_window_tokens) ?? ""),
    // 编辑时按**服务器上现在的样子**回填。缺字段（老后端）回退成 reasoning，
    // 而不是回退成空 —— 空会在保存时把这条连接的角色全撤掉，而人什么都没点。
    roles: backend.roles ?? ["reasoning"],
    api_key: "",
    has_api_key: backend.has_api_key,
  });

  return (
    <>

      {/* 模型角色 —— 主模型只是其中一个（reasoning）。
          此前这一段只有"Default model"一行，于是节点里的辅助模型（审图 VLM）
          在界面上完全不存在：既看不见它是谁，也没法换。现在按角色目录渲染，
          目录来自 API，前端不枚举。 */}
      {showRoles && <section className="settings-compact-section">
        <div className="settings-compact-heading">
          <div>
            <h2>{t({ zh: "模型角色", en: "Model roles" })}</h2>
            <p>{t({ zh: "为每项工作指定一个模型。改动只对新会话生效。", en: "Choose a model for each kind of work. Changes apply to new sessions only." })}</p>
          </div>
        </div>
        <div className="settings-row-group">
          {roles.isLoading && !roles.data && <div className="settings-row"><Skeleton height={34} /></div>}
          {/* 目录读不到就照实说是部署问题，别渲染成一个空列表 —— 空列表长得
              像"这套部署没有角色"，人会去找一个根本不存在的开关。 */}
          {roles.isError && (
            <div className="settings-row settings-error-row" role="alert">
              {roles.error instanceof Error ? roles.error.message : t({ zh: "无法加载模型角色。", en: "Model roles could not be loaded." })}
            </div>
          )}
          {(roles.data ?? []).map((role) => {
            const candidates = backendsForRole(visibleBackends, role.id);
            const bound = candidates.find((backend) => backend.id === role.bound_backend_id);
            // 局面，不是权限：一个研究员**有权**填这个槽（后端建个人连接从不
            // 查管理权限），但他一条连接都改不动 —— 于是"去下面某条上勾"这
            // 句话对他是死路。两件事得分开算，才说得出他走得通的那一步。
            const situation = {
              canSelect,
              candidateCount: candidates.length,
              canAuthorizeExisting: hasEditableBackend(visibleBackends),
              canRegister: canAdd,
              hasAnyConnection: visibleBackends.length > 0,
            };
            return (
              <div className="settings-row" key={role.id}>
                <span>
                  <strong>{role.title}{role.required ? "" : ` · ${t({ zh: "可选", en: "optional" })}`}</strong>
                  <small>{role.description}</small>
                </span>
                <span className="settings-control-stack">
                  <select
                    aria-label={t({ zh: "「{role}」用哪条连接", en: "Connection for the {role} role" }, { role: role.title })}
                    value={bound?.id ?? ""}
                    disabled={!canSelect || candidates.length === 0 || setRoleDefault.isPending}
                    onChange={(event) => {
                      const backend = candidates.find((item) => item.id === event.target.value);
                      if (backend) setRoleDefault.mutate({ backend, role: role.id });
                    }}
                  >
                    <option value="">
                      {candidates.length === 0 ? t({ zh: "这个角色还没有可用的连接", en: "No connection authorized for this role" }) : t({ zh: "未指定", en: "Not assigned" })}
                    </option>
                    {candidates.map((backend) => (
                      <option key={backend.id} value={backend.id}>
                        {modelBackendDisplayName(backend, lang)} · {modelBackendModelLabel(backend, lang)}
                      </option>
                    ))}
                  </select>
                  <small>{roleAssignmentHint(role, bound, situation, lang)}</small>
                  {client.setResearchFallback && role.fallback_backend_id !== undefined && (
                    <>
                      <strong>{t({ zh: "研究备用模型", en: "Research fallback" })}</strong>
                      <select
                        aria-label={t({ zh: "研究备用模型", en: "Research fallback" })}
                        value={role.fallback_unavailable ? "unavailable" : (role.fallback_backend_id ?? "")}
                        disabled={!canSelect || setResearchFallback.isPending}
                        onChange={(event) => setResearchFallback.mutate(event.target.value || null)}
                      >
                        <option value="">{t({ zh: "关闭，仅重试原模型", en: "Off · retry the original model" })}</option>
                        {role.fallback_unavailable && (
                          <option value="unavailable" disabled>{t({ zh: "已选连接不可用，请重新选择或关闭", en: "Unavailable · choose another connection or turn off" })}</option>
                        )}
                        {candidates.filter(backend => backend.provider !== "demo").map(backend => (
                          <option key={backend.id} value={backend.id}>
                            {modelBackendDisplayName(backend, lang)} · {modelBackendModelLabel(backend, lang)} · {backend.base_url || backend.provider}
                          </option>
                        ))}
                      </select>
                      <small>{t({
                        zh: "适用于此账户的所有自动工作区会话。选择研究或查证材料时主模型不可用，备用连接可接收指令、研究上下文及所需材料，接管本轮和同一会话 5 分钟内的新请求，可能产生费用。",
                        en: "For all automatic workspace sessions on this account. During an outage, the fallback may receive instructions, context and relevant materials for this turn and new requests in this session for 5 minutes. Charges may apply.",
                      })}</small>
                    </>
                  )}
                  {/* 缺口和补口接在一起。此前"注册一条自己的连接"这条唯一
                      走得通的路，入口只在另一段的标题旁边叫「添加模型」，
                      跟"我缺一个审图模型"在界面上没有任何关联。 */}
                  {canAdd && candidates.length === 0 && (
                    <button
                      type="button"
                      className="settings-secondary-action settings-role-action"
                      onClick={() => setEditing({ ...EMPTY_FORM, roles: [role.id] })}
                    >
                      <Plus size={13} />{t({ zh: "给这个角色配一个模型", en: "Register a model for this role" })}</button>
                  )}
                </span>
              </div>
            );
          })}
        </div>
      </section>}

      <section className="settings-compact-section">
        <div className="settings-compact-heading">
          <div><h2>{t({ zh: "模型连接", en: "Model connections" })}</h2></div>
          {/* 加一条连接此前要 `model_backends.manage` —— 研究员永远没有这个
              权限，于是整段（列表 + Add）对他们不存在，界面上没有任何"加个模型"
              的入口。而后端 POST /model-backends 从来不查这个权限：它把新连接
              存进调用者自己管得着的 scope，研究员就是个人 scope。按钮补回来。 */}
          {canAdd && <button type="button" className="settings-secondary-action" onClick={() => setEditing(EMPTY_FORM)}><Plus size={13} />{t({ zh: "添加模型", en: "Add model" })}</button>}
        </div>
        <div className="settings-row-group model-connection-group">
          {backends.isLoading && !backends.data && <div className="settings-row"><Skeleton height={34} /></div>}
          {backends.isError && <div className="settings-row settings-error-row" role="alert">{t({ zh: "无法加载模型连接。", en: "Model connections could not be loaded." })}</div>}
          {visibleBackends.length === 0 && !backends.isLoading && !backends.isError && <div className="settings-row settings-empty-row">{t({ zh: "还没有模型连接。", en: "No model connections yet." })}</div>}
          {sharedBackendCount > 0 && (
            <div className="settings-row settings-disabled-row">
              <span><strong><LockKeyhole size={14} /> {t({ zh: "{n} 条由管理员维护", en: "{n} maintained by an administrator" }, { n: sharedBackendCount })}</strong><small>{t({ zh: "组织的连接在这里只读，由组织管理员维护。", en: "Organisation connections are read-only here and maintained by an organisation administrator." })}</small></span>
              <span>{t({ zh: "只读", en: "Read only" })}</span>
            </div>
          )}
          {visibleBackends.map((backend) => {
            // 能不能改由后端答（`editable` = 这条连接的 scope 是不是你管得着的那个）。
            const actions = { canEdit: backend.editable };
            const result = results[backend.id];
            const current = result && result.model === backend.model &&
              result.last_probe_at === backend.last_probe_at ? result : undefined;
            return (
              <div className="settings-row model-connection-row" key={backend.id}>
                <span className={cn("model-status-dot", `status-${backend.status}`)} title={modelBackendStatusLabel(backend.status, lang)} aria-label={modelBackendStatusLabel(backend.status, lang)} />
                <span className="model-connection-identity">
                  <strong>{modelBackendDisplayName(backend, lang)}</strong>
                  {backend.effective_window_tokens != null && <small>
                    {t({ zh: "连接窗口", en: "Window" })} {backend.effective_window_tokens.toLocaleString()}
                    {" · "}{t({ zh: "登记", en: "Registered" })} {backend.registered_window_tokens?.toLocaleString() ?? "—"}
                    {" · "}{t({ zh: "目录", en: "Catalog" })} {backend.catalog_window_tokens?.toLocaleString() ?? "—"}
                    {backend.context_window_tokens == null && t({ zh: "（估计）", en: " (estimate)" })}
                  </small>}
                  <small>
                    {modelBackendModelLabel(backend, lang)} · {managementLabel(backend, lang)} · <KeyRound size={11} /> {backend.has_api_key ? t({ zh: "已保存", en: "Key saved" }) : t({ zh: "未保存", en: "No key" })}
                  </small>
                </span>
                {/* status 是判决，这里是**证据有多旧**。合并范围与密钥进左侧副标题后，
                    校验状态获得充裕空间，不再被硬截断。 */}
                <span className={cn("model-connection-fact", probeFreshness(backend, Date.now(), lang).kind === "stale" && "is-stale")}>
                  <small>{modelBackendStatusLabel(backend.status, lang)}</small>
                  <strong title={backend.last_probe_detail ?? undefined}>
                    {backend.has_api_key ? t({ zh: "凭据", en: "Credential" }) : t({ zh: "连接", en: "Connection" })}
                    {" · "}{probeSummary(backend, Date.now(), lang)}
                  </strong>
                  <span className="model-inference-result" role="status">
                    {inferenceSummary(current, lang)}
                  </span>
                </span>
                {/* 能建就得能删 —— 否则一条填错的连接（provider 选错、地址
                    打错）会永远留在列表里。侧栏那边删除藏在右键里，因为误点
                    的代价是别人的研究；这里是管理面，代价是重建一条连接，
                    常驻按钮 + 点名确认更合适。 */}
                <span className="model-connection-control">
                  {/* 不受 canEdit 门控：只让管理员测，等于让其他人继续对着
                      陈旧的 Ready 猜。 */}
                  <button
                    type="button"
                    disabled={probe.isPending}
                    title={t({ zh: "连接通过后发送一次最小推理请求，可能产生少量费用。", en: "After the connection check, send a minimal inference request. A small charge may apply." })}
                    onClick={() => probe.mutate(backend)}
                  >
                    {t({ zh: "测试推理", en: "Test model" })}
                  </button>
                  {actions.canEdit && (
                    <button
                      type="button"
                      disabled={toggleEnabled.isPending}
                      onClick={() => toggleEnabled.mutate(backend)}
                    >
                      {backend.is_enabled === false ? t({ zh: "启用", en: "Enable" }) : t({ zh: "停用", en: "Disable" })}
                    </button>
                  )}
                  {actions.canEdit && <button type="button" onClick={() => editBackend(backend)}>{t({ zh: "编辑", en: "Edit" })}</button>}
                  {actions.canEdit && (
                    <button
                      type="button"
                      className="is-danger"
                      disabled={remove.isPending}
                      onClick={() => {
                        if (!globalThis.confirm(t({ zh: `删除模型连接「${modelBackendDisplayName(backend, lang)}」？已有会话不受影响。`, en: `Delete the model connection "${modelBackendDisplayName(backend, lang)}"? Existing sessions are unaffected.` }))) return;
                        remove.mutate(backend);
                      }}
                    >
                      {t({ zh: "删除", en: "Delete" })}
                    </button>
                  )}
                </span>
              </div>
            );
          })}
        </div>
      </section>

      {client.setConcurrency && (
        <ModelConcurrencySettings
          backends={visibleBackends}
          save={client.setConcurrency}
          queryKey={keys.backends}
        />
      )}

      {editing && (
        <ConnectionDialog
          form={editing}
          saving={save.isPending}
          scopeLabel={newConnectionScope}
          roleCatalog={roles.data ?? []}
          onChange={setEditing}
          onClose={() => setEditing(null)}
          onSave={() => save.mutate(editing)}
        />
      )}
    </>
  );
}
