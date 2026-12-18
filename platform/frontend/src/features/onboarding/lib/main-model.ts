import type { QueryClient } from "@tanstack/react-query";
import type { ModelRole, SaveModelBackendRequest } from "@/lib/api";
import type { Phrase } from "@/shared/i18n";
import { qk } from "../../../lib/query/keys.ts";
import { coversTheMainRole } from "./steps.ts";

type ModelApi = {
  listModelRoles(): Promise<ModelRole[]>;
  saveModelBackend(data: SaveModelBackendRequest, id?: string): Promise<{ id: string } | undefined>;
  setRoleDefaultBackend(id: string, role: string): Promise<unknown>;
};

/** 保存连接、指派默认、读回运行时绑定。任一步失败都留在模型卡片。 */
export async function saveMainModel({
  api, client, connection, roleId, savedIds, t,
}: {
  api: ModelApi;
  client: QueryClient;
  connection: SaveModelBackendRequest;
  roleId?: string;
  savedIds: Map<string, string>;
  t: (phrase: Phrase) => string;
}) {
  const required = roleId || (await api.listModelRoles()).find((role) => role.required)?.id;
  if (!required) throw new Error(t({
    zh: "暂时无法读取主模型角色，请重试。", en: "Could not load the main model role. Please retry.",
  }));

  // 连接可能已写入，但设默认或读回失败。此时重试应更新相同端点，不能重复创建。
  // 仅在这张卡片打开期间保存端点和 ID，不记录密钥。
  const endpoint = JSON.stringify([connection.provider, connection.base_url, connection.model]);
  const saved = await api.saveModelBackend({ ...connection, roles: [required] }, savedIds.get(endpoint));
  if (!saved?.id) throw new Error(t({
    zh: "未能确认模型连接已保存，请重试。", en: "Could not confirm that the connection was saved. Please retry.",
  }));
  savedIds.set(endpoint, saved.id);
  try {
    await api.setRoleDefaultBackend(saved.id, required);
    // 横幅和开场共享这次读回，避免更早发出的请求把旧状态覆盖回来。
    const roles = await api.listModelRoles();
    await client.cancelQueries({ queryKey: qk.modelRoles() });
    client.setQueryData(qk.modelRoles(), roles);
    const bound = roles.filter((role) => role.id === required && role.bound_backend_id === saved.id);
    if (!coversTheMainRole(bound)) throw new Error(t({
      zh: "连接已保存，但还没有生效。请检查模型和凭据后重试。",
      en: "Connection saved, but this model is not active. Check the model and credentials, then retry.",
    }));
  } finally {
    void client.invalidateQueries({ queryKey: qk.modelBackends() });
  }
}
