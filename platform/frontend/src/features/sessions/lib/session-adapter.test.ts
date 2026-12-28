import test from "node:test";
import assert from "node:assert/strict";
import {
  adaptCanonicalMessages,
  adaptCanonicalSession,
  adaptExecutionView,
  adaptSessionNavigation,
  groupSession,
  groupSessions,
} from "./session-adapter.ts";

const view = (overrides = {}) => ({
  phase: "ended" as const,
  waitingOn: null,
  outcome: "ok" as const,
  error: null,
  canStop: false,
  canSend: true,
  label: "Completed",
  runId: "run-a",
  since: "2026-08-03T09:00:00Z",
  ...overrides,
});

test("resource notices apply only to identified live runs and clear on stop", () => {
  for (const kind of ["experiment", "pressure"]) {
    const resourceNotice = { kind, message: "Warning" };
    const live = view({ phase: "alive", resourceNotice });
    assert.deepEqual(adaptExecutionView(live).resourceNotice, resourceNotice);
    for (const patch of [{ phase: "ended" }, { phase: "interrupted" }, { stopping: true },
      { runId: null }, { resourceNotice: null }, { resourceNotice: { kind, message: " " } },
      { resourceNotice: { kind: "unknown", message: "x" } }]) {
      assert.equal(adaptExecutionView({ ...live, ...patch }).resourceNotice, undefined);
    }
  }
});

const canonical = (overrides: Record<string, unknown> = {}) => ({
  id: "session-a",
  projectId: "project-a",
  title: "Map the current evidence landscape",
  lifecycleStatus: "active" as const,
  createdAt: "2026-08-03T09:00:00Z",
  updatedAt: "2026-08-03T10:00:00Z",
  executionView: view(),
  runCount: 1,
  retryCount: 1,
  usage: {
    promptTokens: 100,
    completionTokens: 50,
    totalTokens: 150,
    cost: 0.02,
    currency: "USD",
    coverage: "complete" as const,
  },
  ...overrides,
});

/** 下面这些用例看的是形状，不看文案 —— 语言随便定一种。 */
const adapt = (payload: Parameters<typeof adaptCanonicalSession>[0]) => adaptCanonicalSession(payload, "en");

test("navigation keeps pending reviews, token counts and permissions with either server shape", () => {
  const payload = {
    ...canonical(),
    capabilities: ["drive" as const],
    executionView: view({
      phase: "alive", waitingOn: { kind: "human" },
      answer: { via: "pause", pause: { runId: "run-a", prompt: "Choose a method" } },
    }),
  };
  const full = adapt(payload);
  const navigation = adaptSessionNavigation({
    id: payload.id, projectId: payload.projectId, title: payload.title,
    updatedAt: payload.updatedAt, lifecycleStatus: payload.lifecycleStatus,
    capabilities: payload.capabilities, executionView: payload.executionView, usage: { totalTokens: 150 },
  }, "en");
  assert.deepEqual(navigation, adaptSessionNavigation(payload, "en"));
  assert.deepEqual(navigation.execution, full.execution);
  assert.equal(navigation.execution.answer.via, "pause");
  assert.equal(navigation.usage.totalTokens, 150);
  assert.deepEqual(navigation.capabilities, ["drive"]);
  assert.equal("conflictCount" in navigation, false);
});

test("a canonical session renders the backend view instead of deriving one", () => {
  const session = adapt(canonical());
  assert.equal(session.execution.phase, "ended");
  assert.equal(session.execution.outcome, "ok");
  assert.equal(session.runCount, 1);
  assert.equal(session.usage.totalTokens, 150);
  assert.equal(session.retryCount, 1);
  assert.equal(session.baseCommitSha, null);
  assert.equal(session.headCommitSha, null);
});

test("canonical Session carries the two git commits that bound it", () => {
  // 版本 = git 提交（RFC X1）。从前这里是 project_revisions 的 id 与自增号 ——
  // 一个只在那张表里有意义的号码；现在是能拿去 `git show` 的东西。
  const session = adapt(canonical({
    baseCommitSha: "a".repeat(40),
    headCommitSha: "b".repeat(40),
    aheadBy: 3,
    behindBy: 1,
  }));
  assert.equal(session.baseCommitSha, "a".repeat(40));
  assert.equal(session.headCommitSha, "b".repeat(40));
  assert.equal(session.aheadBy, 3);
  assert.equal(session.behindBy, 1);
});

test("canonical Session exposes the real Git branch and immutable commit identities", () => {
  const session = adapt(canonical({
    gitBranch: "session/session-a",
    gitBaseCommitSha: "1111111111111111111111111111111111111111",
    gitHeadCommitSha: "2222222222222222222222222222222222222222",
  }));

  assert.equal(session.gitBranch, "session/session-a");
  assert.equal(session.gitBaseCommitSha, "1111111111111111111111111111111111111111");
  assert.equal(session.gitHeadCommitSha, "2222222222222222222222222222222222222222");
});

test("group priority keeps conflict and attention visible before running or unpublished", () => {
  const conflicted = adapt(canonical({ conflictCount: 1, executionView: view({ phase: "alive", outcome: null }) }));
  const unpublished = adapt(canonical({ unpublishedChangeCount: 2 }));
  const archived = adapt(canonical({ lifecycleStatus: "archived" as const }));
  assert.equal(groupSession(conflicted), "needs_attention");
  assert.equal(groupSession(unpublished), "unpublished");
  assert.equal(groupSession(archived), "archived");
});

test("a session with no unpublished file changes stays in recent", () => {
  // 从前这里还有一个 changeSetStatus（open / publishing）参与判断 —— 那是
  // change_sets 表的状态机。现在只有一个事实：git 上有没有还没发布的改动。
  const nothingPending = adapt(canonical({ unpublishedChangeCount: 0 }));
  const pending = adapt(canonical({ unpublishedChangeCount: 2 }));

  assert.equal(groupSession(nothingPending), "recent");
  assert.equal(groupSession(pending), "unpublished");
});

test("session groups are sorted by last activity and every session appears once", () => {
  const older = adapt(canonical({ id: "old", updatedAt: "2026-08-02T10:00:00Z" }));
  const newer = adapt(canonical({ id: "new", updatedAt: "2026-08-03T11:00:00Z" }));
  const groups = groupSessions([older, newer]);
  assert.deepEqual(groups.recent.map((item) => item.id), ["new", "old"]);
  assert.equal(Object.values(groups).flat().length, 2);
});

test("canonical messages preserve runId independently from commandId", () => {
  const [message] = adaptCanonicalMessages([{
    id: "message-a",
    sessionId: "session-a",
    sequence: 1,
    role: "system",
    content: "Execution failed",
    commandId: "command-a",
    runId: "run-a",
    createdAt: "2026-08-04T00:00:00Z",
  }]);

  assert.equal(message.commandId, "command-a");
  assert.equal(message.runId, "run-a");
  assert.equal(message.role, "system");
});


test("没有标题、认不出是谁时，补的那几个字跟着界面语言走", () => {
  // 2026-10-20 以前这几个字是写死的英文：中文界面的会话列表上会冒出
  // "Untitled research"，开车的人显示成 "Project member"。
  const bare = canonical({ title: "", primaryDriverUserId: "someone-else", createdByUserId: null });
  const zh = adaptCanonicalSession(bare, "zh");
  const en = adaptCanonicalSession(bare, "en");
  assert.equal(zh.title, "未命名的研究");
  assert.equal(en.title, "Untitled research");
  assert.equal(zh.driverLabel, "项目成员");
  assert.equal(en.driverLabel, "Project member");
  assert.equal(zh.creatorLabel, "未指定");
  assert.equal(en.creatorLabel, "Unassigned");
});


test("completion recovery carries a distinct non-tool action and keeps old servers readable", () => {
  const payload = canonical({ executionView: view({ phase: "alive", outcome: null,
    waitingOn: { kind: "completion" }, canStop: true, completions: [
      { runId: "original-child", notice: "Delivery not sealed", canResume: true, recoverable: true },
    ] }) });
  const session = adapt(payload);
  assert.deepEqual(session.execution.waitingOn, { kind: "completion" });
  assert.deepEqual(session.execution.completions, [
    { runId: "original-child", notice: "Delivery not sealed", canResume: true, recoverable: true },
  ]);
  assert.deepEqual(adapt(canonical()).execution.completions, []);
});

test("observer repair and a pending scientific assessment do not create a human wait", () => {
  const observation = {
    workerState: "working", recordingDelayed: true, observer: "recovering", heartbeatAt: "2026-12-15T09:00:00Z",
    lastProgressAt: "2026-12-15T08:54:00Z", disconnectCount: 185,
    firstDisconnectAt: "2026-12-15T08:58:00Z", lastDisconnectAt: "2026-12-15T08:59:45Z",
    pendingStudy: { dispatchId: "d", testId: "T3", count: 1, conformance: "failed", owedBy: "analysis" },
  };
  const active = view({ phase: "alive", observation, answer: { via: "composer" } });
  const execution = adaptExecutionView(active);
  assert.equal(execution.observation?.recordingDelayed, true);
  assert.equal(execution.observation?.observer, "recovering");
  assert.equal(execution.observation?.pendingStudy?.testId, "T3");
  assert.equal(execution.observation?.disconnectCount, 185);
  assert.equal(execution.answer.via, "composer");
  assert.equal(execution.waitingOn, null);
  for (const patch of [{ phase: "ended" }, { runId: null }, { stopping: true }]) {
    assert.equal(adaptExecutionView({ ...active, ...patch }).observation, undefined);
  }
  const invalid = { ...observation, observer: ["connected"] };
  assert.equal(adaptExecutionView({ ...active, observation: invalid }).observation, undefined);
  const malformed = { ...observation, recordingDelayed: "false", pendingStudy: { owedBy: "analysis" }, heartbeatAt: "yesterday" };
  const checked = adaptExecutionView({ ...active, observation: malformed });
  assert.equal(checked.observation?.pendingStudy, undefined);
  assert.equal(checked.observation?.heartbeatAt, null);
  assert.equal(checked.observation?.recordingDelayed, false);
});
