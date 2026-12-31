import assert from "node:assert/strict";
import childProcess from "node:child_process";
import { mkdirSync, mkdtempSync, writeFileSync } from "node:fs";
import { syncBuiltinESMExports } from "node:module";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

import {
  CONTEXT_CLOSE,
  CONTEXT_NAME,
  CONTEXT_OPEN,
  collectTurnEvent,
  completedSteps,
  createPlugin,
  ensureService,
  pickTurnMessages,
  readInstallToken,
  renderContext,
} from "../index.js";

function makeHome({ nonce = "abc" } = {}) {
  const home = mkdtempSync(join(tmpdir(), "dsh-memory-"));
  mkdirSync(join(home, "run"), { recursive: true });
  mkdirSync(join(home, "installs", "dsh-1"), { recursive: true });
  writeFileSync(
    join(home, "run", "service.json"),
    JSON.stringify({ port: 1234, instance_nonce: nonce, protocol: 1 }),
  );
  writeFileSync(join(home, "installs", "dsh-1", "token"), "token-1\n");
  writeFileSync(
    join(home, "installs", "dsh-1", "install.json"),
    JSON.stringify({ host: "dsh", state: "connected" }),
  );
  return home;
}

test("DSH never starts a stopped service, even in a normal home", async (t) => {
  const home = mkdtempSync(join(tmpdir(), "dsh-memory-"));
  mkdirSync(join(home, "run"));
  const launches = ["spawnSync", "spawn", "execFile", "execFileSync", "exec", "execSync", "fork"]
    .map(name => t.mock.method(childProcess, name, () => assert.fail("unexpected process launch")));
  syncBuiltinESMExports();
  try {
    assert.equal(await ensureService(home), null);
    for (const launch of launches) assert.equal(launch.mock.callCount(), 0);
  } finally {
    t.mock.restoreAll();
    syncBuiltinESMExports();
  }
});

function fakeFetch(handler) {
  const calls = [];
  const impl = async (url, options = {}) => {
    calls.push({ url, options });
    const result = handler(url, options);
    if (result instanceof Error) throw result;
    return result;
  };
  impl.calls = calls;
  return impl;
}

const okJson = (body) => ({ ok: true, json: async () => body });

function callsTo(fetchImpl, path) {
  return fetchImpl.calls.filter((call) => call.url.endsWith(path));
}

test("assemble appends one named context", async () => {
  const home = makeHome();
  const fetchImpl = fakeFetch((url) => {
    if (url.endsWith("/local/status")) return okJson({ instance_nonce: "abc" });
    return okJson({ view: { items: [{ content: "remembered fact" }] }, notice: null });
  });
  const plugin = createPlugin({ env: { JIUWEN_MEMORY_HOME: home }, fetchImpl, home });
  const payload = { session_id: "s1", turn_id: "t1", prompt: "why?", contexts: [] };
  const result = await plugin.hooks["system-prompt/assemble"](payload);
  assert.equal(result.contexts.length, 1);
  assert.equal(result.contexts[0].name, CONTEXT_NAME);
  assert.match(result.contexts[0].content, /remembered fact/);
  assert.ok(result.contexts[0].content.startsWith(`${CONTEXT_OPEN}\n`));
  assert.ok(result.contexts[0].content.endsWith(`\n${CONTEXT_CLOSE}`));
  const recall = callsTo(fetchImpl, "/local/hook/recall")[0];
  assert.equal(recall.options.method, "POST");
});

test("renderContext wraps memory in the shared markers", () => {
  assert.equal(
    renderContext({ items: [{ content: "remembered fact" }] }, "not bound"),
    "<agent-memory-context>\nnot bound\n- remembered fact\n</agent-memory-context>",
  );
  assert.equal(renderContext({ items: [] }, null), "");
  assert.equal(renderContext(null, null), "");
});

test("renderContext neutralizes marker literals in memory bodies", () => {
  const text = renderContext(
    { items: [{ content: `fact ${CONTEXT_OPEN} inner ${CONTEXT_CLOSE}` }] },
    null,
  );
  assert.equal(text.split(CONTEXT_OPEN).length - 1, 1, "only the wrapper opens");
  assert.equal(text.split(CONTEXT_CLOSE).length - 1, 1, "only the wrapper closes");
  assert.ok(text.includes("‹agent-memory-context›"), "embedded open is neutralized");
  assert.ok(text.includes("‹/agent-memory-context›"), "embedded close is neutralized");
});

test("assemble leaves the payload alone when the service is unreachable", async () => {
  const home = mkdtempSync(join(tmpdir(), "dsh-memory-"));
  const fetchImpl = fakeFetch(() => new Error("refused"));
  const plugin = createPlugin({
    env: { JIUWEN_MEMORY_HOME: home },
    fetchImpl,
    home,
  });
  const payload = { session_id: "s1", prompt: "why?", contexts: [] };
  const result = await plugin.hooks["system-prompt/assemble"](payload);
  assert.deepEqual(result.contexts, []);
  assert.equal(fetchImpl.calls.length, 0);
});

test("assemble refuses a stale instance nonce", async () => {
  const home = makeHome({ nonce: "old" });
  const fetchImpl = fakeFetch(() => okJson({ instance_nonce: "new" }));
  const plugin = createPlugin({ env: { JIUWEN_MEMORY_HOME: home }, fetchImpl, home });
  const payload = { session_id: "s1", prompt: "why?", contexts: [] };
  const result = await plugin.hooks["system-prompt/assemble"](payload);
  assert.deepEqual(result.contexts, []);
  assert.equal(callsTo(fetchImpl, "/local/hook/recall").length, 0);
});

test("turn/end captures only the human prompt and final answer", async () => {
  const home = makeHome();
  const fetchImpl = fakeFetch(() => okJson({ status: "committed" }));
  const plugin = createPlugin({ env: { JIUWEN_MEMORY_HOME: home }, fetchImpl, home });
  const payload = {
    session_id: "s1",
    turn_id: "t1",
    events: [
      { source: "system", type: "system/message", text: "system prompt" },
      { source: "user", type: "user/message", text: "fix the bug" },
      { source: "tool", type: "tool/result", text: "tool output" },
      { source: "assistant", type: "assistant/message", text: "done: changed x" },
    ],
  };
  await plugin.hooks["turn/end"](payload);
  const capture = callsTo(fetchImpl, "/local/hook/capture")[0];
  const body = JSON.parse(capture.options.body);
  assert.equal(body.prompt, "fix the bug");
  assert.equal(body.answer, "done: changed x");
  assert.equal(body.turn_id, "t1");
});

test("turn/end without a human message writes nothing", async () => {
  const home = makeHome();
  const fetchImpl = fakeFetch(() => okJson({ status: "committed" }));
  const plugin = createPlugin({ env: { JIUWEN_MEMORY_HOME: home }, fetchImpl, home });
  await plugin.hooks["turn/end"]({
    session_id: "s1",
    turn_id: "t1",
    events: [{ source: "assistant", type: "assistant/message", text: "hi" }],
  });
  assert.equal(callsTo(fetchImpl, "/local/hook/capture").length, 0);
});

test("pickTurnMessages ignores injected memory and tool events", () => {
  const { prompt, answer } = pickTurnMessages([
    { source: "user", type: "user/message", text: "q1" },
    { source: "user", type: "user/message", text: "q2" },
    { source: "tool", type: "tool/result", text: "t" },
    { type: "assistant/message", text: "a1" },
    { type: "assistant/message", text: "a2" },
  ]);
  assert.equal(prompt, "q2");
  assert.equal(answer, "a2");
});

test("install token can be resolved uniquely without an explicit id", () => {
  const home = makeHome();
  assert.equal(readInstallToken(home, "", {}), "token-1");
  assert.equal(readInstallToken(home, "missing", {}), "");
});

test("Cordis keeps only completed non-memory calls from the current user turn", () => {
  const events = [];
  const input = "a".repeat(2200) + "utf-8-sig";
  const result = "runner\n" + "x".repeat(6000) + "8 passed";
  for (const event of [
    {type: "user/message", data: {source: {kind: "user"}, content: "run"}},
    {type: "tool/call", data: {turn: 5, callId: "old", name: "bash"}},
    {type: "tool/result", data: {turn: 5, callId: "old", output: "stale"}},
    {type: "tool/call", data: {turn: 6, callId: "m", name: "agent_memory_search"}},
    {type: "tool/result", data: {turn: 6, message: {toolCallId: "m", content: "memory"}}},
    {type: "tool/call", data: {turn: 6, callId: "r", name: "pwsh", arguments: input}},
    {type: "tool/result", data: {turn: 6, message: {toolCallId: "r", content: result}}},
    {type: "assistant/message", data: {turn: 6, message: {content: "done"}}},
  ]) collectTurnEvent(events, event, "6");
  assert.deepEqual(pickTurnMessages(events), {prompt: "run", answer: "done"});
  assert.deepEqual(completedSteps(events), [{tool: "pwsh", input, result, error: false}]);
  collectTurnEvent(events, {type: "user/message", source: "user", text: "next"}, "6");
  assert.deepEqual(pickTurnMessages(events), {prompt: "next", answer: ""});
  assert.deepEqual(completedSteps(events), []);
});

test("Cordis drops orphan results but preserves the final failure in a long turn", () => {
  const events = [];
  const add = (type, data) => collectTurnEvent(events, {type, data}, "1");
  add("user/message", {source: "user", text: "run"});
  for (let i = 0; i < 201; i++) {
    const callId = String(i);
    add("tool/call", {name: "bash", arguments: {}, callId});
    add("tool/result", {message: {
      toolCallId: callId, content: [{type: "text", text: callId}], isError: i === 200,
    }});
  }
  add("assistant/message", {text: "done"});
  assert.deepEqual(pickTurnMessages(events), {prompt: "run", answer: "done"});
  const steps = completedSteps(events);
  assert.equal(steps.length, 199);
  assert.deepEqual(steps.at(-1), {tool: "bash", input: "{}", result: "200", error: true});
  collectTurnEvent(events, {type: "turn/start", data: {turn: 2}}, "2");
  assert.deepEqual(events, []);
});

test("DSH bounds long UTF-8 logs without dropping the exit envelope or test summary", () => {
  const command = "pytest";
  const events = [
    { type: "tool/call", data: { callId: "a", name: "bash", arguments: {command} } },
    { type: "tool/result", data: { callId: "a", exitCode: 0, command,
      message: {content: [], output: "start" + "日志🧪".repeat(70000) + "8 passed"} } },
  ];
  const steps = completedSteps(events);
  assert.ok(Buffer.byteLength(JSON.stringify(steps)) <= 640 * 1024);
  const result = JSON.parse(steps[0].result);
  assert.equal(result.exitCode, 0);
  assert.ok(result.output.startsWith("start") && result.output.endsWith("8 passed"));
  assert.equal(result.output, Buffer.from(result.output).toString());
  const data = events[1].data;
  data.output = "flat";
  data.message = {content: []};
  assert.equal(JSON.parse(completedSteps(events)[0].result).output, "flat");
  delete data.output;
  data.result = {output: "nested"};
  assert.equal(JSON.parse(completedSteps(events)[0].result).output, "nested");
  delete data.result;
  assert.deepEqual(JSON.parse(completedSteps(events)[0].result),
    {kind: "foreground", exitCode: 0, command, output: ""});
  delete data.exitCode;
  assert.deepEqual(completedSteps(events), []);
});
