import assert from "node:assert/strict";
import test from "node:test";
import { ApiClient } from "./api.ts";
import {
  availabilityPollInterval, canKeepCachedSession, canReuseRemoteLogin, changeProjectRuntime, runtimeCheckTarget,
  runtimeUpdateOffer, runtimeUpdateStep, runtimeVersionSummary, shouldPromptRuntimeUpdate,
  createSettingsVersionReader, retryRemoteOperation, runtimeUpdateMode,
} from "./remote-runtime.ts";

test("remote operation polling stops on expired IDs and bounds transient retries", () => {
  const http = (status: number) => Object.assign(new Error("fixture"), { status });
  for (const status of [400, 401, 403, 404, 409]) {
    assert.equal(retryRemoteOperation(0, http(status)), false);
  }
  for (const error of [new TypeError("offline"), http(408), http(429), http(503)]) {
    assert.deepEqual([0, 1, 2].map(n => retryRemoteOperation(n, error)), [true, true, false]);
  }
});

test("settings checks use three slots and never start a queued server after it leaves the viewport", async () => {
  const started: string[] = [];
  const release: (() => void)[] = [];
  const read = createSettingsVersionReader(async id => {
    started.push(id);
    await new Promise<void>(resolve => release.push(resolve));
    return { name: id, remote_version: "1", desktop_version: "1", update_available: false, supports_unattended: true };
  });
  const signals = Array.from({ length: 5 }, () => new AbortController());
  const calls = signals.map((item, i) => read(String(i), item.signal));
  assert.deepEqual(started, ["0", "1", "2"]);
  signals[3].abort();
  await assert.rejects(calls[3], { name: "AbortError" });
  release[0]();
  await calls[0];
  assert.deepEqual(started, ["0", "1", "2", "4"]);
  release.slice(1).forEach(done => done());
  await Promise.all([calls[1], calls[2], calls[4]]);
});

function recordingClient(payload: unknown = {}) {
  const requests: { url: string; init: RequestInit }[] = [];
  const client = new ApiClient((async (url, init) => {
    requests.push({ url: String(url), init: init ?? {} });
    return new Response(JSON.stringify(payload), { status: 200 });
  }) as typeof fetch);
  client.askingAbout({ project: "previous-project" });
  return { client, requests };
}

test("remote folder browsing names the server and never inherits the current project", async () => {
  const { client, requests } = recordingClient({ available: true });
  await client.listProjectFolders("/srv/研究 data", "remote:lab");
  const headers = new Headers(requests[0].init.headers);
  assert.equal(headers.get("X-Remote-Server"), "remote:lab");
  assert.equal(headers.get("X-Project"), null);
  assert.equal(new URL(requests[0].url, "http://desktop").searchParams.get("path"), "/srv/研究 data");
});

test("changing runtime always resets the previous machine's root folder", () => {
  const before = { name: "Study", home: "", root_folder: "/Users/me/study" };
  assert.deepEqual({ ...before, ...changeProjectRuntime("remote:lab") }, {
    name: "Study", home: "remote:lab", root_folder: null,
  });
  assert.deepEqual(changeProjectRuntime(""), { home: "", root_folder: null });
});

test("settings checks saved servers even before the tunnel opens, except after manual disconnect", () => {
  const server = { id: "remote:lab", connected: false, version: "0.5.18" };
  assert.equal(runtimeCheckTarget(server), server.id);
  assert.equal(runtimeCheckTarget({ ...server, enabled: true }), server.id);
  assert.equal(runtimeCheckTarget({ ...server, enabled: false }), "");
});

test("version feedback distinguishes matching, newer, and unreported versions", () => {
  const current = {
    name: "lab", remote_version: "0.5.24", desktop_version: "0.5.24",
    supports_unattended: true, update_available: false,
  };
  assert.match(runtimeVersionSummary(current).zh, /0\.5\.24.*同步/);
  const newer = { ...current, remote_version: "0.10.1" };
  assert.match(runtimeVersionSummary(newer).zh, /0\.10\.1.*0\.5\.24.*无需更新/);
  assert.equal(runtimeUpdateOffer("remote:lab", newer), null);
  for (const incomplete of [{ ...current, remote_version: null }, { ...current, desktop_version: null }]) {
    assert.match(runtimeVersionSummary(incomplete).zh, /无法获取/);
    assert.match(runtimeVersionSummary(incomplete).en, /unavailable/);
    assert.equal(runtimeUpdateOffer("remote:lab", incomplete), null);
  }
});

test("remote sessions prompt once per server and version pair while settings stays inline", () => {
  const version = {
    name: "lab", remote_version: "0.5.21", desktop_version: "0.5.24",
    supports_unattended: false, update_available: true,
  };
  const deferred = new Set<string>();
  const offer = runtimeUpdateOffer("remote:lab", version)!;
  assert.equal(shouldPromptRuntimeUpdate("settings", offer.key, deferred), false);
  assert.equal(shouldPromptRuntimeUpdate("session", offer.key, deferred), true);
  assert.equal(shouldPromptRuntimeUpdate("project", offer.key, deferred), true);
  deferred.add(offer.key);
  const again = runtimeUpdateOffer("remote:lab", version)!;
  assert.equal(shouldPromptRuntimeUpdate("session", again.key, deferred), false);
  assert.equal(again.versions.desktop_version, "0.5.24");
  const other = runtimeUpdateOffer("remote:other", version)!;
  const next = runtimeUpdateOffer("remote:lab", { ...version, desktop_version: "0.5.25" })!;
  assert.equal(shouldPromptRuntimeUpdate("session", other.key, deferred), true);
  assert.equal(shouldPromptRuntimeUpdate("session", next.key, deferred), true);
});

test("automation waits for an idle runtime, skips unknown or deferred offers and pins both versions", async () => {
  const id = "remote:lab";
  const deferred = new Set<string>();
  const version = {
    name: "lab", remote_version: "0.5.22", desktop_version: "0.5.24",
    supports_unattended: true, update_available: true,
  };
  const idle = { ...version, update_idle: true };
  assert.equal(runtimeUpdateMode(id, version, deferred), "manual");
  assert.equal(runtimeUpdateMode(id, { ...version, update_idle: null }, deferred), "manual");
  assert.equal(runtimeUpdateMode(id, { ...version, update_idle: false }, deferred), "wait");
  assert.equal(runtimeUpdateMode(id, idle, deferred), "automatic");
  assert.equal(runtimeUpdateMode("", idle, deferred), "none");
  assert.equal(runtimeUpdateMode(id, { ...idle, update_available: false }, deferred), "none");
  const offer = runtimeUpdateOffer(id, idle)!;
  const { client, requests } = recordingClient();
  await client.updateRemoteRuntime(id, { ...offer.versions, automatic: true });
  assert.deepEqual(JSON.parse(String(requests[0].init.body)), {
    remote_version: "0.5.22", desktop_version: "0.5.24", automatic: true,
  });
  deferred.add(offer.key);
  assert.equal(runtimeUpdateMode(id, idle, deferred), "manual");
  assert.equal(runtimeUpdateMode("remote:second", idle, deferred), "automatic");
});

test("a legacy server requires an explicit update with the confirmed versions", async () => {
  const { client, requests } = recordingClient({
    name: "lab", remote_version: "0.5.20", desktop_version: "0.5.22",
    supports_unattended: false, update_available: true,
  });
  const server = "remote:lab";
  const version = await client.remoteRuntimeVersion(server);
  assert.match(runtimeVersionSummary(version).zh, /0\.5\.20.*可更新至 0\.5\.22/);
  assert.equal(requests.length, 1);
  assert.match(requests[0].url, /remote-servers\/remote%3Alab\/version$/);
  assert.equal(requests[0].init.method ?? "GET", "GET");
  assert.equal(requests[0].init.cache, "no-store");
  const offer = runtimeUpdateOffer(server, version)!;
  assert.notEqual(offer.key, runtimeUpdateOffer("remote:other", version)?.key);
  assert.notEqual(offer.key, runtimeUpdateOffer(server, { ...version, desktop_version: "0.5.23" })?.key);
  assert.equal(runtimeUpdateOffer("", version), null);
  assert.equal(runtimeUpdateOffer("organisation", version), null);
  assert.equal(runtimeUpdateOffer(server, { ...version, update_available: false }), null);
  assert.equal(runtimeUpdateOffer(server, { ...version, remote_version: null }), null);
  await client.updateRemoteRuntime(server, offer.versions);
  assert.match(requests[1].url, /remote-servers\/remote%3Alab\/update$/);
  assert.equal(requests[1].init.method, "POST");
  assert.deepEqual(JSON.parse(String(requests[1].init.body)), {
    remote_version: "0.5.20", desktop_version: "0.5.22",
  });
  for (const { init } of requests) {
    assert.equal(new Headers(init.headers).has("X-Project"), false);
    assert.equal(new Headers(init.headers).has("X-Remote-Server"), false);
  }
});

test("update feedback starts immediately and only shows a percentage for the upload", () => {
  assert.match(runtimeUpdateStep(null).label.zh, /准备更新/);
  assert.match(runtimeUpdateStep({ phase: "connecting" }).label.en, /Connecting/);
  for (const percent of [0, 42, 100]) {
    const step = runtimeUpdateStep({ phase: "uploading", upload_percent: percent });
    assert.match(step.label.zh, /上传安装包/);
    assert.equal(step.percent, percent);
  }
  assert.equal(runtimeUpdateStep({ phase: "uploading" }).percent, undefined);
  const installing = runtimeUpdateStep({ phase: "installing", upload_percent: 100 });
  assert.match(installing.label.zh, /安装/);
  assert.equal(installing.percent, undefined);
  const checking = runtimeUpdateStep({ phase: "checking" });
  assert.match(checking.label.en, /Verifying/);
  assert.equal(checking.percent, undefined);
});

test("server management and operation polling always stay on the desktop", async () => {
  const { client, requests } = recordingClient({ items: [] });
  await client.listRemoteServers();
  await client.remoteConnectionOperation("operation/1");
  await client.disconnectRemoteServer("remote:lab");
  for (const request of requests) {
    const headers = new Headers(request.init.headers);
    assert.equal(headers.get("X-Project"), null);
    assert.equal(headers.get("X-Remote-Server"), null);
  }
  assert.match(requests[2].url, /remote-servers\/remote%3Alab\/disconnect$/);
  assert.equal(requests[2].init.method, "POST");
  assert.equal(requests.some((request) => /cancel|terminate/.test(request.url)), false);
});

test("remote model credentials and role assignments target only their selected server", async () => {
  const { client, requests } = recordingClient({ roles: [] });
  const models = client.remoteModels("remote:lab");
  await models.roles();
  await models.setRoleDefault("model/1", "reasoning");
  await models.setEnabled("model/1", true);
  assert.equal(requests.length, 3);
  for (const request of requests) {
    const headers = new Headers(request.init.headers);
    assert.equal(headers.get("X-Remote-Server"), "remote:lab");
    assert.equal(headers.get("X-Project"), null);
  }
  assert.match(requests[1].url, /model%2F1\/roles\/reasoning\/default$/);
});

test("project creation sends its server and server-side root together", async () => {
  const { client, requests } = recordingClient({ id: "created" });
  await client.createProject({ name: "Long study", home: "remote:lab", root_folder: "/srv/study" });
  assert.deepEqual(JSON.parse(String(requests[0].init.body)), {
    name: "Long study", home: "remote:lab", root_folder: "/srv/study",
  });
});

test("availability checks are bounded read-only requests on the desktop", async () => {
  const { client, requests } = recordingClient({ state: "unavailable" });
  await client.remoteServerAvailability("remote:lab");
  const request = requests[0];
  assert.match(request.url, /remote-servers\/remote%3Alab\/availability$/);
  assert.equal(new Headers(request.init.headers).get("X-Project"), null);
  assert.equal(request.init.method ?? "GET", "GET");
  assert.ok(request.init.signal instanceof AbortSignal);
  assert.equal(requests.some((item) => /stream|cancel|stop/.test(item.url)), false);
});

test("unavailable APIs are checked less often without changing task state", () => {
  assert.equal(availabilityPollInterval("online"), 5000);
  assert.equal(availabilityPollInterval("unavailable"), 15000);
  assert.equal(availabilityPollInterval("disconnected"), 15000);
});

test("cached conversations remain readable when a background refresh fails", () => {
  const session = { id: "session", status: "running" };
  const messages = { items: [{ role: "assistant", content: "Previous progress" }] };
  assert.equal(canKeepCachedSession(session, messages), true);
  assert.equal(canKeepCachedSession(session, { items: [] }), true);
  assert.equal(canKeepCachedSession(undefined, messages), false);
  assert.equal(canKeepCachedSession(session, undefined), false);
  assert.equal(session.status, "running");
});

test("saved SSH logins stay bound to the selected server, method and key", () => {
  const server = { id: "remote:a", auth_method: "key" as const, identity_file: "key", remember_secret: true };
  const form = { ...server, server_id: server.id };
  assert.equal(canReuseRemoteLogin(server, form), true);
  assert.equal(canReuseRemoteLogin(undefined, form), false);
  assert.equal(canReuseRemoteLogin({ ...server, remember_secret: false }, form), false);
  assert.equal(canReuseRemoteLogin(server, { ...form, server_id: "remote:b" }), false);
  assert.equal(canReuseRemoteLogin(server, { ...form, identity_file: "other" }), false);
  assert.equal(canReuseRemoteLogin(server, { ...form, auth_method: "password" }), false);
});

test("signing in sends only the explicit login to the recorded desktop connection", async () => {
  const { client, requests } = recordingClient({ connected: true });
  const login = { auth_method: "password" as const, secret: "test-only", remember_secret: false };
  await client.loginRemoteServer("remote:lab", login);
  assert.equal(requests.length, 1);
  const [{ url, init }] = requests;
  assert.match(url, /remote-servers\/remote%3Alab\/login$/);
  assert.equal(init.method, "POST");
  assert.deepEqual(JSON.parse(String(init.body)), login);
  assert.equal(new Headers(init.headers).get("X-Project"), null);
  assert.equal(new Headers(init.headers).get("X-Remote-Server"), null);
});

test("an old status cannot overwrite the connection recovered during a request", async () => {
  let finish!: (value: Response) => void;
  let reads = 0;
  const client = new ApiClient(async () => {
    if (++reads === 1) return new Promise<Response>(resolve => { finish = resolve; });
    return Response.json({ state: "online" });
  });
  const old = client.remoteServerAvailability("remote:lab");
  client.invalidateRemoteAvailability("remote:lab");
  assert.equal((await client.remoteServerAvailability("remote:lab")).state, "online");
  finish(Response.json({ state: "authentication_required" }));
  await old;
  assert.equal((await client.remoteServerAvailability("remote:lab")).state, "online");
  assert.equal(reads, 2);
});

test("connection changes refresh the list and only the affected remote project sessions", async () => {
  const { QueryClient } = await import("@tanstack/react-query");
  const { refreshRemoteConnection } = await import("./query/remote-connection.ts");
  const { qk } = await import("./query/keys.ts");
  const cache = new QueryClient();
  cache.setQueryData(qk.projects(), [
    { id: "a", home: { kind: "remote", connection_id: "remote:lab" } },
    { id: "b", home: { kind: "remote", connection_id: "remote:other" } },
    { id: "c", home: { kind: "local" } },
  ]);
  for (const id of ["a", "b", "c"]) {
    cache.setQueryData(qk.project(id), { id });
    cache.setQueryData(qk.sessions(id), []);
  }
  cache.setQueryData(qk.remoteAvailability("remote:lab"), { state: "authentication_required" });
  await refreshRemoteConnection(cache, "remote:lab");
  assert.ok(cache.getQueryState(qk.projects())?.isInvalidated);
  assert.ok(cache.getQueryState(qk.remoteAvailability("remote:lab"))?.isInvalidated);
  for (const id of ["a", "b", "c"]) {
    assert.equal(cache.getQueryState(qk.project(id))?.isInvalidated, id === "a");
    assert.equal(cache.getQueryState(qk.sessions(id))?.isInvalidated, id === "a");
  }
  cache.clear();
});
