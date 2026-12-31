"use client";

import { useMemo, useState } from "react";
import Link from "next/link";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowUpRight, Laptop, Plus, Server } from "lucide-react";
import { api } from "@/lib/api";
import { qk } from "@/lib/query/keys";
import { refreshRemoteConnection } from "@/lib/query/remote-connection";
import { runtimeCheckTarget, type RemoteServer } from "@/lib/remote-runtime";
import { RemoteRuntimeUpdate, useRemoteRuntime } from "@/features/update/RemoteRuntimeUpdate";
import { useComputeInventory } from "@/features/compute/hooks/useComputeInventory";
import { useProjectCardVisibility } from "@/features/projects/hooks/useProjectCardVisibility";
import { RemoteServerForm } from "@/features/settings/components/RemoteServerForm";
import { ModelConnections, type ModelsClient } from "@/features/settings/components/ModelConnections";
import { Button } from "@/shared/ui";
import { useT } from "@/shared/i18n";

import { formatCapacity as formatBytes } from "@/features/compute/storage";

function LocalComputeStrip() {
  const t = useT();
  const compute = useComputeInventory();
  const data = compute.data;
  if (!data?.capacity) return null;
  const capacity = data.capacity;
  const drives = data.nodes[0]?.storage.drives;
  const activeSessions = data.schedulers.reduce((sum, s) => sum + s.active_sessions, 0);
  return (
    <dl className="runtime-compute-strip" aria-label={t({ zh: "本机实时算力", en: "Local compute capacity" })}>
      <div><dt>CPU</dt><dd>{capacity.cpu_logical_cores === null ? "—" : t({ zh: "{n} 核", en: "{n} cores" }, { n: capacity.cpu_logical_cores })}</dd></div>
      <div><dt>{t({ zh: "可用内存", en: "Memory" })}</dt><dd>{formatBytes(capacity.memory_available_bytes)}</dd></div>
      {drives?.length ? drives.map((d) => (
        <div key={d.drive}>
          <dt>{d.drive} {d.app_data ? t({ zh: "可用 · 应用数据", en: "free · app data" }) : t({ zh: "可用", en: "free" })}</dt>
          <dd>{formatBytes(d.free_bytes)}</dd>
        </div>
      )) : <div><dt>{t({ zh: "可用存储", en: "Storage" })}</dt><dd>{formatBytes(capacity.storage_free_bytes)}</dd></div>}
      <div><dt>GPU</dt><dd>{capacity.gpu_count === null ? "—" : capacity.gpu_count}</dd></div>
      <div><dt>{t({ zh: "运行中", en: "Active" })}</dt><dd>{activeSessions}</dd></div>
    </dl>
  );
}

function RuntimeModels({ server }: { server: RemoteServer }) {
  const t = useT();
  const client = useMemo<ModelsClient>(() => api.remoteModels(server.id), [server.id]);
  return <div className="runtime-models">
    <h3>{t({ zh: "{name} 上的模型与密钥", en: "Models and credentials on {name}" }, { name: server.name })}</h3>
    <p>{t({ zh: "远程 Agent 使用保存在这台服务器上的模型配置。请使用服务器能直接访问的模型地址。", en: "Remote agents use model configuration stored on this server. Use model endpoints reachable directly from the server." })}</p>
    <ModelConnections client={client} keys={{ backends: qk.runtimeModels(server.id), roles: qk.runtimeModelRoles(server.id) }}
      canSelect canAdd newConnectionScope={t({ zh: "这台个人服务器", en: "This personal server" })} />
  </div>;
}

function RemoteLogin({ server, onClose }: { server: RemoteServer; onClose: () => void }) {
  const t = useT();
  const cache = useQueryClient();
  const login = useMutation({
    gcTime: 0,
    retry: false,
    mutationFn: (data: FormData) => {
      if (server.auth_method === "config") throw new Error(t({
        zh: "认证方式已切换到本机 SSH 配置，请使用连接检查。",
        en: "Authentication changed to local SSH configuration. Use Check connection.",
      }));
      return api.loginRemoteServer(server.id, {
        auth_method: server.auth_method, secret: String(data.get("secret")),
        remember_secret: data.has("remember"),
      });
    },
    onSuccess: async () => {
      await refreshRemoteConnection(cache, server.id);
      onClose();
    },
  });
  return <form className="runtime-connection-form" onSubmit={event => {
    event.preventDefault();
    login.mutate(new FormData(event.currentTarget));
  }}>
    <p>{t({ zh: "沿用现有服务器配置，只验证登录信息。不会安装或重启远程后端。",
      en: "Verify the existing connection without installing or restarting the server." })}</p>
    <fieldset disabled={login.isPending}>
      <label>{server.auth_method === "password"
        ? t({ zh: "SSH 密码", en: "SSH password" })
        : t({ zh: "密钥口令", en: "Key passphrase" })}
        <input type="password" name="secret" required autoComplete="off" />
      </label>
      <label className="runtime-check">
        <input type="checkbox" name="remember" defaultChecked={server.remember_secret} />
        {t({ zh: "在本机加密记住登录凭据", en: "Remember this login encrypted on this computer" })}
      </label>
      <small>{server.remember_secret
        ? t({ zh: "取消勾选后，登录成功时将删除原有登录凭据。", en: "Uncheck to remove the saved login after signing in." })
        : t({ zh: "不勾选时仅本次使用，重启后需重新登录。", en: "Leave unchecked to sign in again after restarting." })}</small>
    </fieldset>
    {login.error && <p className="settings-inline-error" role="alert">{login.error.message}</p>}
    <div className="settings-form-actions">
      <Button type="button" size="sm" variant="ghost" onClick={onClose} disabled={login.isPending}>{t({ zh: "取消", en: "Cancel" })}</Button>
      <Button type="submit" size="sm" loading={login.isPending}>{t({ zh: "登录", en: "Sign in" })}</Button>
    </div>
  </form>;
}

function RemoteServerCard({ server, editing, onEdit, modelsOpen, onToggleModels }: {
  server: RemoteServer;
  editing: boolean;
  onEdit: () => void;
  modelsOpen: boolean;
  onToggleModels: () => void;
}) {
  const t = useT();
  const cache = useQueryClient();
  const [signingIn, setSigningIn] = useState(false);
  const { rowRef, visible } = useProjectCardVisibility<HTMLElement>();
  const operation = useMutation({
    mutationFn: async (action: "check" | "disconnect" | "remove") => {
      if (action === "check") await api.checkRemoteServer(server.id);
      if (action === "disconnect") await api.disconnectRemoteServer(server.id);
      if (action === "remove") await api.removeRemoteServer(server.id);
    },
    onSuccess: async (_, action) => {
      if (action === "disconnect" && modelsOpen) onToggleModels();
      await refreshRemoteConnection(cache, server.id);
    },
  });
  // The settings list can contain many servers. Only visible cards need a live check.
  const runtime = useRemoteRuntime(!visible || editing || signingIn || operation.isPending ? "" : runtimeCheckTarget(server), "settings");
  const busy = editing || signingIn || operation.isPending || runtime.updating;
  const disconnected = server.enabled === false;
  const connected = !disconnected && !runtime.error && (server.connected || !!runtime.data);

  return <section ref={rowRef} className="runtime-card" aria-label={server.name}>
    <h2>
      <Server size={16} />
      <span>{server.name}</span>
      <small className={`runtime-status-pill ${connected ? "is-connected" : ""}`}>
        {connected ? t({ zh: "已连接", en: "Connected" }) : t({ zh: "未连接", en: "Disconnected" })}
      </small>
    </h2>
    <p className="runtime-endpoint">
      <code>{server.username ? `${server.username}@` : ""}{server.host}{server.port ? `:${server.port}` : ""}</code>
      {(disconnected || runtime.error) && server.version && t({ zh: " · 上次部署 {version}", en: " · Last installed {version}" }, { version: server.version })}
    </p>
    <p>{t({ zh: "项目和运行记录保存在服务器上。断开连接或关闭桌面不会停止远程任务。", en: "Projects and run records live on the server. Disconnecting or closing the desktop does not stop remote tasks." })}</p>
    {/* Reserve the status line before observing the card. Adding it later can push
        another visible server out of the viewport just after its check starts. */}
    {disconnected
      ? <small className="runtime-version-note">{t({ zh: "点击「连接检查」恢复连接后即可检查更新。", en: "Use Check connection to reconnect and check for updates." })}</small>
      : runtime.id
        ? <RemoteRuntimeUpdate runtime={runtime} surface="settings" />
        : <small className="runtime-version-note" aria-hidden="true">&nbsp;</small>}
    {server.credential_error && <p className="settings-inline-error" role="alert">
      {t({ zh: "无法读取本机加密凭据。请检查系统钥匙串或应用数据目录，再重新配置连接。",
        en: "Cannot read encrypted credentials. Check the OS keychain or app data directory, then reconfigure the connection." })}
    </p>}
    {signingIn && <RemoteLogin server={server} onClose={() => { operation.reset(); setSigningIn(false); }} />}
    <div className="runtime-actions">
      <Button size="sm" disabled={busy} onClick={() => operation.mutate("check")}>
        {operation.isPending && operation.variables === "check"
          ? t({ zh: "正在连接…", en: "Connecting…" })
          : t({ zh: "连接检查", en: "Check connection" })}
      </Button>
      <Button size="sm" disabled={busy || !runtime.id || runtime.checking} onClick={() => void runtime.retry()}>
        {t({ zh: "检查更新", en: "Check for updates" })}
      </Button>
      {server.auth_method !== "config" && !server.credential_error && !signingIn &&
        <Button size="sm" variant="ghost" disabled={busy} onClick={() => setSigningIn(true)}>
          {t({ zh: "重新登录", en: "Sign in again" })}
        </Button>}
      <Button size="sm" variant="ghost" disabled={busy} onClick={onEdit}>{t({ zh: "重新配置", en: "Reconfigure" })}</Button>
      <Button size="sm" variant="ghost" disabled={busy} onClick={onToggleModels}>{t({ zh: "模型与密钥", en: "Models & credentials" })}</Button>
      <Button size="sm" variant="ghost" disabled={busy || disconnected} onClick={() => operation.mutate("disconnect")}>{t({ zh: "断开连接", en: "Disconnect" })}</Button>
      <Button size="sm" variant="ghost" disabled={busy} onClick={() => operation.mutate("remove")}>{t({ zh: "移除连接", en: "Remove connection" })}</Button>
    </div>
    {operation.error && <p className="settings-inline-error" role="alert">{operation.error.message}</p>}
    {modelsOpen && <RuntimeModels server={server} />}
  </section>;
}

export default function RuntimeSettingsPage() {
  const t = useT();
  const servers = useQuery({ queryKey: qk.remoteServers(), queryFn: () => api.listRemoteServers() });
  const [editing, setEditing] = useState<RemoteServer | "new" | null>(null);
  const [models, setModels] = useState<string | null>(null);
  return <div className="settings-page runtime-settings">
    <header className="settings-page-header settings-header-with-action">
      <div>
        <h1>{t({ zh: "算力与环境", en: "Compute & runtimes" })}</h1>
        <p>{t({ zh: "查看本机算力并管理远程服务器。新建项目时可选择在其中任一环境中运行。", en: "Inspect local compute capacity and manage remote servers for projects and agents." })}</p>
      </div>
      {!editing && (
        <button type="button" className="settings-secondary-action" onClick={() => setEditing("new")}>
          <Plus size={13} />{t({ zh: "添加服务器", en: "Add server" })}
        </button>
      )}
    </header>

    <section className="settings-compact-section">
      <div className="settings-compact-heading">
        <div><h2>{t({ zh: "本机算力", en: "Local computer" })}</h2></div>
        <Link className="settings-inline-link" href="/compute">
          {t({ zh: "完整算力诊断", en: "Full compute diagnostics" })}<ArrowUpRight size={13} />
        </Link>
      </div>
      <section className="runtime-card">
        <h2>
          <Laptop size={16} />
          <span>{t({ zh: "本机（默认）", en: "This computer (default)" })}</span>
          <small className="runtime-status-pill is-connected">{t({ zh: "默认环境", en: "Default" })}</small>
        </h2>
        <p>{t({ zh: "项目和 Agent 默认在当前电脑上运行。", en: "Projects and agents run on this computer by default." })}</p>
        <LocalComputeStrip />
      </section>
    </section>

    <section className="settings-compact-section">
      <div className="settings-compact-heading">
        <div><h2>{t({ zh: "远程服务器", en: "Remote servers" })}</h2></div>
      </div>
      {servers.data && servers.data.items.length === 0 && !editing && (
        <div className="settings-row-group">
          <div className="settings-row settings-empty-row">
            <span>
              <strong>{t({ zh: "尚未连接远程服务器", en: "No remote servers connected" })}</strong>
              <small>{t({ zh: "添加 Linux/GPU 服务器后，项目和实验将直接在远端运行，关闭桌面不会中断。", en: "Add a Linux or GPU server to run projects remotely without keeping this app open." })}</small>
            </span>
          </div>
        </div>
      )}
      {servers.data?.items.map((server) => <RemoteServerCard key={server.id} server={server}
        editing={editing !== "new" && editing?.id === server.id} onEdit={() => setEditing(server)}
        modelsOpen={models === server.id} onToggleModels={() => setModels(models === server.id ? null : server.id)} />)}
      {servers.error && <p className="settings-inline-error" role="alert">{servers.error.message}</p>}
      {editing && <RemoteServerForm key={editing === "new" ? "new" : editing.id}
        server={editing === "new" ? undefined : editing} onCancel={() => setEditing(null)}
        onDone={(server) => { setEditing(null); setModels(server.id); }} />}
    </section>
  </div>;
}
