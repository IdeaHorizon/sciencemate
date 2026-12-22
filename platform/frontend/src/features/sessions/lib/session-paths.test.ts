import test from "node:test";
import assert from "node:assert/strict";
import { projectSessionsCollectionPath } from "./session-paths.ts";

test("session index explicitly requests archived sessions", () => {
  assert.equal(
    projectSessionsCollectionPath("project/a", { includeArchived: true }),
    "/projects/project%2Fa/sessions?includeArchived=true",
  );
});

test("session creation keeps the collection path free of list filters", () => {
  assert.equal(projectSessionsCollectionPath("project-a"), "/projects/project-a/sessions");
});

test("navigation requests the compact projection including archived sessions", () => {
  assert.equal(
    projectSessionsCollectionPath("a/b", { includeArchived: true, navigation: true }),
    "/projects/a%2Fb/sessions?includeArchived=true&view=navigation",
  );
});
