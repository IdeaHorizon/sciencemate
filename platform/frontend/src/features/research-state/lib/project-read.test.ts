import assert from "node:assert/strict";
import test from "node:test";
import { QueryClient, QueryObserver } from "@tanstack/react-query";
import { qk } from "../../../lib/query/keys.ts";
import { projectRead } from "./project-read.ts";
import { researchMemoryKey, researchReviewKey } from "./research-session.ts";

test("panel remounts reuse fresh results and a sibling session update refreshes them", async () => {
  const client = new QueryClient();
  const keys = [researchReviewKey("p", "a"), researchMemoryKey("p", "a"), qk.projectRecords("p", "a")];
  let calls = 0;
  const visit = async () => {
    for (const queryKey of keys) {
      const observer = new QueryObserver(client, {
        queryKey,
        ...projectRead(client, "p", async () => ++calls),
      });
      const stop = observer.subscribe(() => {});
      await new Promise(resolve => setImmediate(resolve));
      assert.equal(typeof observer.getCurrentResult().data, "number");
      stop();
    }
  };
  const update = (timestamp: string) => client.setQueryData(qk.sessions("p"), [{ id: "b", updatedAt: timestamp }]);
  update("one");
  await visit();
  update("one");
  await visit();
  await visit();
  assert.equal(calls, 3);
  update("two");
  await visit();
  assert.equal(calls, 6);
  await client.invalidateQueries({ queryKey: keys[0], exact: true });
  await visit();
  assert.equal(calls, 7);
  client.clear();
});
