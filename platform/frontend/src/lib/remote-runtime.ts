export type RemoteServer = {
  id: string;
  name: string;
  host: string;
  username: string;
  port: number | null;
  auth_method: "config" | "key" | "password";
  identity_file: string;
  fingerprint: string;
  runtime_port: number;
  version: string;
  service_manager: string;
  connected: boolean;
  enabled?: boolean;
  remember_secret?: boolean;
  credential_error?: boolean;
};

export type RemoteServerInput = Pick<RemoteServer,
  "name" | "host" | "username" | "port" | "auth_method" | "identity_file"> & {
  server_id?: string;
  password?: string;
  passphrase?: string;
  fingerprint?: string;
  remember_secret: boolean;
  use_saved_secret?: boolean;
};

export function canReuseRemoteLogin(
  server: Pick<RemoteServer, "id" | "auth_method" | "identity_file" | "remember_secret"> | undefined,
  form: Pick<RemoteServerInput, "server_id" | "auth_method" | "identity_file">,
) {
  return !!server?.remember_secret && server.id === form.server_id
    && server.auth_method === form.auth_method && (form.auth_method === "password"
      || (form.auth_method === "key" && form.identity_file === server.identity_file));
}

export type RuntimeOperation = {
  id: string;
  phase: "connecting" | "uploading" | "installing" | "checking" | "ready" | "host_key" | "failed";
  upload_percent?: number | null;
  done: boolean;
  busy?: boolean;
  fingerprint?: string;
  error?: string;
  server?: RemoteServer;
};

/** Only the transfer has a measurable total. Installation and verification are separate steps. */
export function runtimeUpdateStep(operation?: Pick<RuntimeOperation, "phase" | "upload_percent"> | null) {
  switch (operation?.phase) {
    case "connecting":
      return { label: { zh: "正在连接服务器", en: "Connecting to the server" } };
    case "uploading":
      return {
        label: { zh: "正在上传安装包", en: "Uploading the update" },
        percent: operation.upload_percent,
      };
    case "installing":
      return { label: { zh: "正在安装并重启服务", en: "Installing the update and restarting the service" } };
    case "checking":
      return { label: { zh: "正在验证连接和版本", en: "Verifying the connection and version" } };
    default:
      return { label: { zh: "正在准备更新", en: "Preparing the update" } };
  }
}

export type RuntimeVersion = {
  name: string;
  remote_version: string | null;
  desktop_version: string | null;
  update_available: boolean;
  update_idle?: boolean | null;
  supports_unattended: boolean | null;
  supports_continuous_research?: boolean;
};

/** A tunnel can be cold on startup. Only an explicit disconnect opts out of checks. */
export function runtimeCheckTarget(server: Pick<RemoteServer, "id" | "enabled">) {
  return server.enabled === false ? "" : server.id;
}

/** An expired operation ID is terminal. Retry transport errors and temporary HTTP failures twice. */
export function retryRemoteOperation(failures: number, error: Error) {
  if (failures >= 2) return false;
  const status = "status" in error ? error.status : undefined;
  return typeof status !== "number" || status === 408 || status === 429 || status >= 500;
}

/** Large viewports and browsers without IntersectionObserver can expose many cards at once. */
export function createSettingsVersionReader(read: (id: string, signal: AbortSignal) => Promise<RuntimeVersion>) {
  let active = 0;
  const waiting = new Set<() => void>();
  return async (id: string, signal: AbortSignal) => {
    signal.throwIfAborted();
    if (active < 3) {
      active++;
    } else {
      await new Promise<void>((resolve, reject) => {
        const start = () => {
          signal.removeEventListener("abort", cancel);
          resolve();
        };
        const cancel = () => {
          waiting.delete(start);
          reject(signal.reason);
        };
        waiting.add(start);
        signal.addEventListener("abort", cancel, { once: true });
      });
    }
    try {
      signal.throwIfAborted();
      return await read(id, signal);
    } finally {
      const next = waiting.values().next().value;
      if (next) {
        waiting.delete(next);
        next(); // Transfer this slot directly to the next visible server.
      } else active--;
    }
  };
}

export function runtimeVersionSummary({ remote_version: remote, desktop_version: desktop, update_available }: RuntimeVersion) {
  if (!remote) return { zh: "无法获取远程后端版本", en: "Server version unavailable" };
  if (!desktop) return { zh: `远程后端 ${remote}，无法获取桌面端版本`, en: `Server ${remote} · Desktop version unavailable` };
  if (update_available) return { zh: `远程后端 ${remote}，可更新至 ${desktop}`, en: `Server ${remote} · ${desktop} available` };
  if (remote === desktop) return { zh: `远程后端 ${remote}，已与桌面端同步`, en: `Server ${remote} · Matches your desktop` };
  return { zh: `远程后端 ${remote}，桌面端 ${desktop}，无需更新后端`, en: `Server ${remote} · Desktop ${desktop} · No server update needed` };
}

export function runtimeUpdateOffer(id: string, version?: RuntimeVersion) {
  if (!id.startsWith("remote:") || !version?.update_available
      || !version.desktop_version || !version.remote_version) return null;
  const { remote_version, desktop_version } = version;
  return {
    key: JSON.stringify([id, remote_version, desktop_version]),
    versions: { remote_version, desktop_version },
  };
}

/** Only a positive result from a runtime with a guarded switch permits automation. */
export function runtimeUpdateMode(id: string, version: RuntimeVersion, deferred: ReadonlySet<string>) {
  const offer = runtimeUpdateOffer(id, version);
  if (!offer) return "none";
  if (version.update_idle === false) return "wait";
  return version.update_idle === true && !deferred.has(offer.key) ? "automatic" : "manual";
}

export type RuntimeUpdateSurface = "project" | "settings" | "session";

// Settings can show several outdated servers at once. Only a selected server may interrupt.
export function shouldPromptRuntimeUpdate(
  surface: RuntimeUpdateSurface, offerKey: string, deferred: ReadonlySet<string>,
) {
  return surface !== "settings" && !deferred.has(offerKey);
}

export type RemoteAvailability = {
  state: "online" | "unavailable" | "disconnected" | "authentication_required"
    | "verification_required" | "incompatible";
  checked_at: string;
};

export function availabilityPollInterval(state?: RemoteAvailability["state"]) {
  return state === "online" || state === undefined ? 5_000 : 15_000;
}

export function canKeepCachedSession(session: unknown, messages: unknown) {
  return session !== undefined && session !== null && messages !== undefined && messages !== null;
}

/** Root paths are scoped to one machine; changing machines clears a stale choice. */
export function changeProjectRuntime(home: string) {
  return { home, root_folder: null as string | null };
}
