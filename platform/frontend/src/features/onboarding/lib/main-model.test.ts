import assert from "node:assert/strict";
import test from "node:test";
import { QueryClient } from "@tanstack/react-query";
import type { ModelRole, SaveModelBackendRequest } from "@/lib/api";
import { qk } from "../../../lib/query/keys.ts";
import { saveMainModel } from "./main-model.ts";
import { coversTheMainRole } from "./steps.ts";

function role(id: string | null): ModelRole {
  return {
    id: "main", required: true, available: !!id, bound_backend_id: id,
    title: "", description: "", modality: "text", absence_note: "", absence_impact: "",
    bound_display_name: null, bound_model: null,
  };
}

function setup() {
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, gcTime: Infinity } } });
  client.setQueryData(qk.modelRoles(), [role(null)]);
  client.setQueryData(qk.projectModelBackends("p"), []);
  const writes: (string | undefined)[] = [];
  const savedIds = new Map<string, string>();
  const connection = { provider: "local", base_url: "http://localhost", model: "m", display_name: "local" };
  const api = {
    async saveModelBackend(data: SaveModelBackendRequest, id?: string): Promise<{ id: string } | undefined> {
      assert.deepEqual(data.roles, ["main"]);
      writes.push(id);
      return { id: "created" };
    },
    async setRoleDefaultBackend(id: string, roleId: string) {
      assert.equal(id, "created");
      assert.equal(roleId, "main");
    },
    async listModelRoles() { return [role("created")]; },
  };
  const save = (roleId = "main") => saveMainModel({ api, client, connection, roleId, savedIds, t: (text) => text.en });
  const ready = () => coversTheMainRole(client.getQueryData<ModelRole[]>(qk.modelRoles())!);
  return { api, client, save, ready, writes, connection };
}

test("角色未加载时先重取目录，拿不到主角色或连接 ID 都不能越过第一步", async () => {
  const { api, save, writes, ready } = setup();
  api.listModelRoles = async () => [{ ...role("review"), required: false }];
  await assert.rejects(save(""), /load the main model role/);
  assert.deepEqual(writes, []);
  api.listModelRoles = async () => [role(null)];
  api.saveModelBackend = async () => undefined;
  await assert.rejects(save(""), /confirm/);
  assert.equal(ready(), false);
});

test("设默认失败留在卡片，原端点重试更新已有连接，换端点不覆盖之前的连接", async () => {
  const { api, save, writes, ready, connection } = setup();
  const bind = api.setRoleDefaultBackend;
  api.setRoleDefaultBackend = async () => { throw new Error("probe rejected"); };
  await assert.rejects(save(), /probe rejected/);
  assert.equal(ready(), false);
  await assert.rejects(save(), /probe rejected/);
  connection.base_url = "http://localhost:8000";
  api.setRoleDefaultBackend = bind;
  await save();
  assert.deepEqual(writes, [undefined, "created", undefined]);
});

test("绑定请求成功但主模型未生效、绑定到别处或读回失败都不能继续", async () => {
  const { api, save } = setup();
  api.listModelRoles = async () => [role(null)];
  await assert.rejects(save(), /not active/);
  api.listModelRoles = async () => [role("another")];
  await assert.rejects(save(), /not active/);
  api.listModelRoles = async () => { throw new Error("offline"); };
  await assert.rejects(save(), /offline/);
});

test("读回主模型后横幅立即消失，迟到的旧请求不能把横幅带回来，项目模型列表会刷新", async () => {
  const { client, save, ready } = setup();
  let finish!: (roles: ModelRole[]) => void;
  const old = new Promise<ModelRole[]>((resolve) => { finish = resolve; });
  const previous = client.fetchQuery({
    queryKey: qk.modelRoles(), queryFn: () => old, staleTime: 0,
  }).catch(() => undefined);
  assert.equal(ready(), false);
  await save();
  assert.equal(ready(), true);
  finish([role(null)]);
  await previous;
  assert.equal(ready(), true);
  assert.equal(client.getQueryState(qk.projectModelBackends("p"))?.isInvalidated, true);
});
