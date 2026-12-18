import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { qk } from "../../../lib/query/keys.ts";
import { projectToolHref, projectToolSession, researchMemoryKey, researchSessionId } from "./research-session.ts";

const sessions = [
  { id: "a", updatedAt: "2026-12-01", lifecycleStatus: "active" },
  { id: "b", updatedAt: "2026-12-03", lifecycleStatus: "completed" },
  { id: "c", updatedAt: "2026-12-04", lifecycleStatus: "archived" },
] as const;

test("当前会话决定读哪个工作区，另一分支更活跃或另一个窗口切了会话都不影响它", () => {
  assert.equal(researchSessionId("a", sessions, "b"), "a");
  assert.equal(researchSessionId("a", [], null), "a");
  assert.equal(researchSessionId("c", sessions, "b"), "c");
  assert.notDeepEqual(researchMemoryKey("p"), researchMemoryKey("p", "main"));
  assert.notDeepEqual(researchMemoryKey("p", "a"), researchMemoryKey("p", "b"));
  assert.notDeepEqual(qk.projectRecords("p", "a"), qk.projectRecords("p", "b"));
});

test("项目工具页保留新旧链接中显式选择的会话，优先使用工具栏的参数", () => {
  assert.equal(projectToolSession(new URLSearchParams("session_id=archived%2Fa")), "archived/a");
  assert.equal(projectToolSession(new URLSearchParams("sessionId=b&session_id=a")), "b");
  assert.equal(projectToolSession(new URLSearchParams("")), undefined);
});

test("裸项目入口优先上次打开的会话，已归档或已移除才回到最近可继续的会话", () => {
  assert.equal(researchSessionId(undefined, sessions, "a"), "a");
  assert.equal(researchSessionId(undefined, sessions, "gone"), "b");
  assert.equal(researchSessionId(undefined, sessions, "c"), "b");
  assert.equal(researchSessionId(undefined, [], "a"), undefined);
});

test("进展、记忆、成果和文件完整页能互跳，并回到原会话", () => {
  const project = "p 1";
  const session = "a+#&";
  for (const tool of ["memory", "research-state", "outputs", "files"]) {
    const href = projectToolHref(project, tool, session);
    assert.equal(href, `/projects/p%201/${tool}?sessionId=a%2B%23%26`);
    const restored = new URL(href, "https://example.test").searchParams.get("sessionId");
    assert.equal(restored, session);
    assert.equal(projectToolHref(project, "chat", restored), "/projects/p%201/sessions/a%2B%23%26");
  }
  assert.equal(projectToolHref("p", "chat"), "/projects/p/chat");
  assert.equal(projectToolHref("p", "files"), "/projects/p/files");
});

test("抽屉和完整页都把原会话交给后端定位工作区，继续研究默认沿用会话绑定", () => {
  const source = (path: string) => readFileSync(new URL(path, import.meta.url), "utf8");
  const workspace = source("../../sessions/components/SessionWorkspace.tsx");
  for (const [panel, tool, view] of [
    ["Progress", "research-state", "research-state/components/ResearchStateView"],
    ["Memory", "memory", "memory/components/ProjectMemoryView"],
  ]) {
    assert.match(workspace, new RegExp(`<Session${panel}Panel[^>]+sessionId=\\{sessionId\\}`));
    const drawer = source(`../../sessions/components/Session${panel}Panel.tsx`);
    assert.ok(drawer.includes(`projectToolHref(projectId, "${tool}", sessionId)`));
    assert.match(drawer, /View projectId=\{projectId\} sessionId=\{sessionId\}/);
    const page = source(`../../../app/(workspace)/projects/[id]/${tool}/page.tsx`);
    assert.match(page, /projectToolSession\(useSearchParams\(\)\)/);
    assert.match(page, /View projectId=\{projectId\} sessionId=\{sessionId\}/);
    assert.match(source(`../../${view}.tsx`), /useProjectTruthSession\(projectId, sessionId\)/);
  }
  assert.match(workspace, /workspaceId=\{session.researchWorkspace\?\.id\}/);
  assert.match(source("../../sessions/components/ResearchWorkspaces.tsx"),
    /sourceId \?\? workspaceId \?\? data\?\.activeWorkspaceId/);
});
