import assert from "node:assert/strict";
import test from "node:test";
import type { CurrentUser, Project } from "../../../lib/api";
import { canStartSession, createProjectWithSession } from "./project-entry.ts";

const user: CurrentUser = {
  id: "owner", display_name: "Owner", email: "owner@example.org",
  is_active: true, role: "researcher", permissions: ["projects.create"],
};
const project: Project = {
  id: "lab/1", name: "Study", status: "active", capabilities: ["drive"],
  active_session_count: 0, description: null, research_domain: null,
  entry_type: null, created_at: "", updated_at: "",
};

test("one submission creates the project and opens its first session directly", async () => {
  const calls: string[] = [];
  const result = await createProjectWithSession({
    user, mode: "api",
    createProject: async () => { calls.push("project"); return project; },
    createSession: async (id) => { calls.push(id); return { id: "session #1" }; },
  });
  assert.deepEqual(calls, ["project", project.id]);
  assert.equal(result.href, "/projects/lab%2F1/sessions/session%20%231");
  assert.equal(result.project.active_session_count, 1);
});

test("a rejected project never starts a session", async () => {
  const failure = new Error("Folder unavailable");
  await assert.rejects(createProjectWithSession({
    user, mode: "api",
    createProject: async () => { throw failure; },
    createSession: async () => assert.fail("unexpected session"),
  }), failure);
});

test("a session failure preserves the new project and its own retry route", async () => {
  const sessionError = new Error("No model configured");
  const result = await createProjectWithSession({
    user, mode: "api",
    createProject: async () => project,
    createSession: async () => { throw sessionError; },
  });
  assert.deepEqual(result, { project, href: "/projects/lab%2F1/chat", sessionError });
});

test("session actions require a writable, live project and the user's create permission", () => {
  assert.equal(canStartSession(user, project, "api"), true);
  assert.equal(canStartSession(user, { ...project, status: "archived" }, "api"), false);
  assert.equal(canStartSession(user, { ...project, capabilities: ["view"] }, "api"), false);
  assert.equal(canStartSession({ ...user, permissions: [] }, project, "api"), false);
  assert.equal(canStartSession(user, undefined, "api"), false);
  assert.equal(canStartSession(user, project, "fixture"), false);
});

test("demo, read-only and already populated projects open without writing a session", async () => {
  const cases: ["fixture" | "api", Project][] = [
    ["fixture", project],
    ["api", { ...project, capabilities: ["view"] }],
    ["api", { ...project, active_session_count: 1 }],
  ];
  for (const [mode, created] of cases) {
    const result = await createProjectWithSession({
      user, mode, createProject: async () => created,
      createSession: async () => assert.fail("unexpected session"),
    });
    assert.deepEqual(result, { project: created, href: "/projects/lab%2F1/chat" });
  }
});
