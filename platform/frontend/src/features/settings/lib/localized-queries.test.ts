import assert from "node:assert/strict";
import test from "node:test";
import { QueryClient, QueryObserver } from "@tanstack/react-query";
import { ApiClient } from "../../../lib/api.ts";
import { qk, organisationKeys } from "../../../lib/query/keys.ts";
import { hasLocalizedContent } from "./localized-queries.ts";

test("language changes refresh translated data without resyncing the entire workspace", () => {
  for (const key of [qk.projects(), qk.notificationSettings(), qk.remoteServers(), qk.remoteVersion("s"),
    qk.projectFilePreview("p", "s", "a"), qk.computeInventory(), qk.installedVersion(), qk.updateStatus("en")]) {
    assert.equal(hasLocalizedContent(key, {}), false, String(key));
  }
  for (const key of [qk.modelRoles(), qk.runtimeModelRoles("s"), organisationKeys.modelRoles(null),
    qk.feedDomains(), qk.feedToday(), qk.skills(), qk.runs("p"), qk.session("p", "s"),
    qk.sessionMessages("p", "s"), qk.sessionEnvironment("p", "s"), ["sidebar", "p"]]) {
    assert.equal(hasLocalizedContent(key, {}), true, String(key));
  }
  assert.equal(hasLocalizedContent(qk.sessions("p"), []), false);
  assert.equal(hasLocalizedContent(qk.sessions("p"), [{ execution: { label: "已完成" } }]), true);
});

test("a shared update check survives closing About, reuses a fresh response and cancels on last exit", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 60_000 } } });
  let calls = 0;
  let cancelled = 0;
  let finish!: () => void;
  const api = new ApiClient((async (_, init) => {
    calls++;
    return await new Promise<Response>((resolve, reject) => {
      finish = () => resolve(new Response(JSON.stringify({ installed_version: "test" })));
      init?.signal?.addEventListener("abort", () => { cancelled++; reject(new Error("abort")); });
    });
  }) as typeof fetch);
  const mount = (language: string) => new QueryObserver(client, {
    queryKey: qk.updateStatus(language),
    queryFn: ({ signal }) => api.getUpdateStatus(signal),
  });
  const banner = mount("zh");
  const exit = banner.subscribe(() => {});
  const close = mount("zh").subscribe(() => {});
  close();
  assert.equal(calls, 1);
  assert.equal(cancelled, 0);
  const result = banner.refetch({ cancelRefetch: false });
  finish();
  assert.equal((await result).data?.installed_version, "test");
  mount("zh").subscribe(() => {})();
  assert.equal(calls, 1);
  exit();
  mount("en").subscribe(() => {})();
  assert.equal(calls, 2);
  assert.equal(cancelled, 1);
  client.clear();
});

test("interface preferences and language hint forward the caller's cancellation signal", async () => {
  const controller = new AbortController();
  const seen: (AbortSignal | null | undefined)[] = [];
  const api = new ApiClient((async (_, init) => {
    seen.push(init?.signal);
    return new Response("{}");
  }) as typeof fetch);
  await Promise.all([api.getInterfaceSettings(controller.signal), api.getInterfaceLanguageHint(controller.signal)]);
  assert.deepEqual(seen, [controller.signal, controller.signal]);
});
