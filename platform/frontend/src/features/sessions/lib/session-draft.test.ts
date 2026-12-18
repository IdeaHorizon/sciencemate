import assert from "node:assert/strict";
import test from "node:test";
import { draftHasPendingPaste } from "../../chat/lib/long-paste.ts";
import {
  createDraftPaste, draftIssue, editDraft, insertDraftPaste, prepareDraft, readSessionDraft, replaceDraftPaste,
  saveSessionDraft, sessionDraftKey, type SessionDraft,
} from "./session-draft.ts";

const payload = "unpublished material\n".repeat(201);
const plain = (text = ""): SessionDraft => ({ text, pastes: [] });
const append = (draft: SessionDraft, seq = 1) =>
  insertDraftPaste(draft, createDraftPaste(payload, seq, "zh"), { start: draft.text.length, end: draft.text.length });

test("a 201-line paste stays local and supports remove, clear, and replacement before Send", async () => {
  const draft = append(plain("查一下"));
  assert.equal(draftHasPendingPaste(draft.text), false, "Send must be available for a local attachment");
  assert.match(draft.text, /201 行/);
  assert.ok(!draft.text.includes("unpublished"));
  const item = draft.pastes[0];
  assert.equal(await item.file.text(), payload);
  for (const deleted of [replaceDraftPaste(draft, item.token), editDraft(draft, ""), editDraft(draft, "新任务")]) {
    assert.equal(deleted.pastes.length, 0);
    assert.equal(await prepareDraft(deleted, "zh", async () => assert.fail("uploaded deleted file"), assert.fail), deleted.text);
  }
  const changed = insertDraftPaste(draft, createDraftPaste(payload, 2, "zh"), { start: 3, end: draft.text.length });
  assert.deepEqual(changed.pastes.map(item => item.token), [changed.text.slice(3)]);
});

test("one explicit Send uploads each local file once and keeps existing file paths and surrounding text", async () => {
  const original = "read sources/already-there.pdf and ";
  const draft = append(plain(original));
  const item = draft.pastes[0];
  const calls: File[] = [];
  const text = await prepareDraft(editDraft(draft, draft.text + " also " + item.token), "en", async file => {
    calls.push(file);
    return { path: "sources/from-draft.txt" };
  }, () => {});
  assert.deepEqual(calls, [item.file]);
  assert.ok(text.startsWith(original));
  assert.equal(text.split("sources/from-draft.txt").length, 3);
  assert.ok(!text.includes(item.token));
});

test("a partial upload failure keeps the draft, retires only completed files and retries the same File", async () => {
  let draft = append(append(plain("compare ")), 2);
  const [first, second] = draft.pastes;
  const saved = (token: string, value: string) => { draft = replaceDraftPaste(draft, token, value); };
  const calls: File[] = [];
  await assert.rejects(prepareDraft(draft, "zh", async file => {
    calls.push(file);
    if (file === second.file) throw new Error("offline");
    return { path: "sources/one.txt" };
  }, saved), /offline/);
  assert.deepEqual(draft.pastes, [second]);
  assert.match(draft.text, /sources\/one.txt/);
  assert.ok(draft.text.includes(second.token));
  const sent = await prepareDraft(draft, "zh", async file => {
    calls.push(file);
    return { path: "sources/two.txt" };
  }, saved);
  assert.equal(sent, draft.text);
  assert.match(sent, /sources\/one.txt.+sources\/two.txt/);
  assert.deepEqual(calls, [first.file, second.file, second.file]);
  assert.deepEqual(draft.pastes, []);
});

test("tab restore is account, project and session scoped, with no file, action, or replay", () => {
  const storage = new Map<string, string>();
  const previous = Object.getOwnPropertyDescriptor(globalThis, "sessionStorage");
  const key = sessionDraftKey("u", "p", "s")!;
  assert.equal(sessionDraftKey(undefined, "p", "s"), null);
  try {
    Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: {
      getItem: (key: string) => storage.get(key),
      setItem: (key: string, value: string) => storage.set(key, value),
      removeItem: (key: string) => storage.delete(key),
    } });
    const text = "先解释一下，不要执行。";
    saveSessionDraft(key, plain(text));
    assert.deepEqual(readSessionDraft(key), { text, omitted: false });
    for (const other of [sessionDraftKey("v", "p", "s"), sessionDraftKey("u", "q", "s"), sessionDraftKey("u", "p", "r")]) {
      assert.equal(readSessionDraft(other!), undefined);
    }
    saveSessionDraft(key, append(plain(text)));
    assert.deepEqual(JSON.parse(storage.get(key)!), { text, omitted: true });
    const partial = { ...append(plain("允许")), reviewId: "A" };
    saveSessionDraft(key, partial);
    const restored = { ...readSessionDraft(key)!, pastes: [] };
    saveSessionDraft(key, restored);
    assert.deepEqual(readSessionDraft(key), { text: "允许", omitted: true, reviewId: "A" });
    assert.equal(draftIssue(restored, "A"), "omitted");
    assert.equal(draftIssue({ ...restored, omitted: false }, "B"), "changed");
    storage.set(key, JSON.stringify({ text, choiceId: "approve", send: true }));
    assert.deepEqual(readSessionDraft(key), { text, omitted: false });
    storage.set(key, "invalid");
    assert.equal(readSessionDraft(key), undefined);
    saveSessionDraft(key, plain(text));
    saveSessionDraft(key, plain());
    assert.equal(storage.size, 0);
    saveSessionDraft(key, plain(payload));
    assert.equal(storage.size, 0);
    Object.defineProperty(globalThis, "sessionStorage", { configurable: true, get: () => { throw new Error("blocked"); } });
    assert.doesNotThrow(() => saveSessionDraft(key, plain(text)));
    assert.equal(readSessionDraft(key), undefined);
  } finally {
    if (previous) Object.defineProperty(globalThis, "sessionStorage", previous);
    else Reflect.deleteProperty(globalThis, "sessionStorage");
  }
});

test("a pending reply cannot silently move to a different request", () => {
  const old = { ...plain("批准执行"), reviewId: "a" };
  assert.equal(draftIssue(old, "a"), null);
  assert.equal(draftIssue(old, "b"), "changed");
  assert.equal(draftIssue(old), "changed");
  assert.equal(draftIssue(plain("1"), "b"), "changed");
  assert.equal(draftIssue(editDraft(old, ""), "b"), null);
  assert.equal(draftIssue(plain("一般任务")), null);
  const attached = append(old);
  assert.equal(draftIssue(attached, "a"), null);
  assert.equal(draftIssue(editDraft(editDraft(attached, "批准执行"), attached.text), "a"), "orphaned");
});
