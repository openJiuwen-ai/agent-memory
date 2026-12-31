// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// @jiuwen/dsh-memory: recall/capture through the local jiuwen-memory service.
//
// The plugin never owns memory state: it discovers the machine's service, verifies the
// instance nonce, and forwards one turn at a time. Any memory failure is a clean no-op
// so a DSH turn is never interrupted.

import { existsSync, readFileSync, readdirSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

export const CONTEXT_NAME = "jiuwen-memory";
export const CONTEXT_OPEN = "<agent-memory-context>";
export const CONTEXT_CLOSE = "</agent-memory-context>";
export const NEUTRAL_OPEN = "‹agent-memory-context›";
export const NEUTRAL_CLOSE = "‹/agent-memory-context›";
export const DEFAULT_HOME = join(homedir(), ".jiuwen-memory");
export const RECALL_TIMEOUT_MS = 2000;

export function resolveHome(env = process.env) {
  return env.JIUWEN_MEMORY_HOME || DEFAULT_HOME;
}

function readJson(path) {
  try {
    return JSON.parse(readFileSync(path, "utf8"));
  } catch {
    return null;
  }
}

// One service per data directory; the discovery file names the live instance.
export function readDiscovery(home) {
  const discovery = readJson(join(home, "run", "service.json"));
  if (!discovery || typeof discovery.port !== "number" || !discovery.instance_nonce) {
    return null;
  }
  return discovery;
}

export function readInstallToken(home, installId, env = process.env) {
  const wanted = installId || env.JIUWEN_MEMORY_INSTALL || "";
  if (wanted) {
    const path = join(home, "installs", wanted, "token");
    return existsSync(path) ? readFileSync(path, "utf8").trim() : "";
  }
  // No explicit install: accept exactly one connected dsh install, as the CLI does.
  const installs = join(home, "installs");
  if (!existsSync(installs)) return "";
  const matches = [];
  for (const name of readdirSync(installs)) {
    const record = readJson(join(installs, name, "install.json"));
    const tokenPath = join(installs, name, "token");
    if (record && record.host === "dsh" && record.state === "connected" && existsSync(tokenPath)) {
      matches.push(readFileSync(tokenPath, "utf8").trim());
    }
  }
  return matches.length === 1 ? matches[0] : "";
}

export function buildRecallRequest({ hostSessionId, turnId, prompt, project, duty, topK }) {
  return {
    host_session_id: hostSessionId,
    turn_id: turnId,
    prompt,
    project: project || undefined,
    duty: duty || undefined,
    top_k: topK || undefined,
  };
}

export function buildCaptureRequest({ hostSessionId, turnId, prompt, answer }) {
  return { host_session_id: hostSessionId, turn_id: turnId, prompt, answer };
}

// Recalled text must not close the wrapper or forge a new block.
export function neutralizeMarkers(text) {
  return String(text)
    .replaceAll(CONTEXT_OPEN, NEUTRAL_OPEN)
    .replaceAll(CONTEXT_CLOSE, NEUTRAL_CLOSE);
}

// The plugin injects only the rendered memory text; the service decides what is written.
export function renderContext(view, notice) {
  const lines = [];
  if (notice) lines.push(notice);
  for (const item of (view && view.items) || []) {
    const content = neutralizeMarkers(String(item.content || "").trim());
    if (content) lines.push(`- ${content}`);
  }
  const text = lines.join("\n");
  if (!text) return "";
  return `${CONTEXT_OPEN}\n${text}\n${CONTEXT_CLOSE}`;
}

export function parseContexts(payload) {
  const contexts = payload && payload.contexts;
  return Array.isArray(contexts) ? contexts : null;
}

export function isHumanMessage(event) {
  if (!event || typeof event !== "object") return false;
  const data = event.data || event.payload || event;
  if ((data.source?.kind || data.source) !== "user") return false;
  const type = event.type || event.event || "";
  return type === "user/message" || type === "message/user";
}

// Cordis emits one event at a time. Keep both halves of a tool step until turn/end.
const TURN_EVENT_LIMIT = 401;
const TURN_EVENTS = new Set(["assistant/message", "message/assistant", "tool/call", "tool/result"]);

export function collectTurnEvent(events, event, turnId) {
  const kind = event?.type || event?.event;
  const data = event?.data || event?.payload || event;
  if (data?.turn != null && String(data.turn) !== String(turnId)) return;
  if (kind === "turn/start") {
    events.length = 0;
  } else if (isHumanMessage(event)) {
    events.length = 0;
    events.push(event);
  } else if (events.length && TURN_EVENTS.has(kind)) {
    events.push(event);
    // Keep the human prompt and the latest events. Never infer a missing call from a result.
    if (events.length > TURN_EVENT_LIMIT) events.splice(1, events.length - TURN_EVENT_LIMIT);
  }
}

// Match the history reader's explicit tool metadata, never the text of stdout.
function explicitFailure(data) {
  const error = data.error;
  const code = data.exit_code ?? data.exitCode;
  const status = typeof data.status === "string" ? data.status.trim().toLowerCase() : "";
  if (data.isError === true || data.is_error === true || data.success === false
      || (Number.isInteger(code) && code !== 0)
      || error === true || ["failed", "error", "failure"].includes(status)) return true;
  if (typeof error === "string") {
    return !["", "false", "null", "0"].includes(error.trim().toLowerCase());
  }
  return error !== null && typeof error === "object" && !Array.isArray(error)
    && Object.keys(error).length > 0;
}

function foregroundExit(data, message) {
  for (const part of [data.value, data.result, message, data]) {
    if (!part || typeof part !== "object" || (part.kind && part.kind !== "foreground")) continue;
    const code = part.exitCode ?? part.exit_code;
    if (Number.isInteger(code)) return part;
  }
  return null;
}

function canVerify(part) {
  return !part.signal && !part.timedOut && !part.timed_out && !part.aborted
    && !part.cancelled && !part.interrupted && !part.truncated && !part.background
    && !part.run_in_background && !part.runInBackground && part.executed !== false
    && (!part.status || ["ok", "success", "completed", "finished", "done"].includes(part.status));
}

export function completedSteps(events) {
  const pending = new Map();
  const seen = new Set();
  let ambiguous = false;
  const steps = [];
  const asText = value => (typeof value === "string" ? value : JSON.stringify(value)) || "";
  for (const event of events || []) {
    if (!event) continue;
    const data = event.data || event.payload || event;
    const kind = event.type || event.event;
    if (isHumanMessage(event) || kind === "turn/start") {
      pending.clear();
      seen.clear();
      ambiguous = false;
      steps.length = 0;
    } else if (kind === "tool/call" && data.callId && typeof data.name === "string"
               && data.name && !data.name.includes("agent_memory_")) {
      if (seen.has(data.callId)) ambiguous = true;
      seen.add(data.callId);
      pending.set(data.callId, {tool: data.name, input: asText(data.arguments)});
    } else if (kind === "tool/result") {
      const message = data.message || data;
      const id = message.toolCallId || data.callId;
      const call = pending.get(id);
      if (!call) {
        if (seen.has(id)) ambiguous = true;
        continue;
      }
      pending.delete(id);
      const exit = call.tool === "bash" ? foregroundExit(data, message) : null;
      const error = explicitFailure(message) || explicitFailure(data)
        || (exit !== null && explicitFailure(exit));
      const content = message.text || message.content;
      const text = Array.isArray(content)
        ? content.filter(p => p && (!p.type || p.type === "text") && typeof p.text === "string"
            && p.text.trim()).map(p => p.text).join("\n")
        : content;
      // DSH may return an empty content array alongside the actual command output.
      const output = [data.value?.output, data.result?.output, message.output, data.output]
        .find(value => typeof value === "string" && value.trim());
      const verified = exit && !error && [data, message, exit].every(canVerify);
      const result = asText(typeof text === "string" ? text.trim() : text)
        || output || (exit ? "" : asText(data.result)) || (error ? "error" : "");
      if (result || verified) steps.push({
        ...call, result, error,
        exit: verified ? {
          kind: "foreground", exitCode: exit.exitCode ?? exit.exit_code,
          command: exit.command ?? exit.cmd,
        } : null,
      });
    }
  }
  if (pending.size || ambiguous) return [];
  // Match the Local transport ceiling. Do not truncate a short turn just because
  // a single test or build returned a long log.
  const priority = steps.map((_, i) => i).reverse();
  const important = i => Number(steps[i].error || steps[i].exit != null);
  priority.sort((a, b) => important(b) - important(a));
  for (const limit of [Infinity, 16384, 4096, 1024, 256]) {
    const keep = new Map();
    let remaining = 640 * 1024;
    for (const i of priority.slice(0, 1024)) {
      const {tool, input, result, error, exit} = steps[i];
      const preview = excerpt(result, limit);
      const step = {
        tool, input: excerpt(input, Math.max(1025, limit)), error,
        result: exit ? JSON.stringify({...exit, output: preview}) : preview,
      };
      const size = Buffer.byteLength(JSON.stringify(step)) + 1;
      if (size <= remaining) {
        keep.set(i, step);
        remaining -= size;
      } else if (limit !== 256) break;
    }
    if (keep.size === Math.min(steps.length, 1024) || limit === 256) {
      return [...keep.keys()].sort((a, b) => a - b).map(i => keep.get(i));
    }
  }
  return [];
}

function excerpt(text, limit) {
  if (text.length <= limit) return text;
  const half = Math.floor((limit - 5) / 2);
  // Avoid splitting a supplementary character at either cut.
  const left = /[\uD800-\uDBFF]$/.test(text.slice(0, half)) ? half - 1 : half;
  const right = /^[\uDC00-\uDFFF]/.test(text.slice(-half)) ? half - 1 : half;
  return text.slice(0, left) + " ... " + text.slice(-right);
}

export function pickTurnMessages(events) {
  let prompt = "";
  let answer = "";
  for (const event of events || []) {
    const data = event?.data || event?.payload || event;
    const message = data?.message || data;
    const content = message?.text || message?.content || "";
    const text = Array.isArray(content)
      ? content.filter(part => part?.type === "text").map(part => part.text).join("\n")
      : content;
    if (isHumanMessage(event)) {
      if (typeof text === "string" && text.trim()) {
        prompt = text;
        answer = "";
      }
      continue;
    }
    const type = (event && (event.type || event.event)) || "";
    const role = event && event.role;
    if ((type === "assistant/message" || type === "message/assistant" || role === "assistant")
        && typeof text === "string" && text.trim()) {
      answer = text;
    }
  }
  return { prompt: prompt.trim(), answer };
}

async function post(baseUrl, token, path, body, fetchImpl = fetch, timeoutMs = 5000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetchImpl(`${baseUrl}${path}`, {
      method: "POST",
      headers: { "content-type": "application/json", authorization: `Bearer ${token}` },
      body: JSON.stringify(body),
      signal: controller.signal,
    });
    if (!response.ok) return null;
    return await response.json();
  } finally {
    clearTimeout(timer);
  }
}

export async function ensureService(home) {
  return readDiscovery(home);
}

export function createPlugin({ env = process.env, fetchImpl = fetch, home } = {}) {
  const dataHome = home || resolveHome(env);

  async function connection(callFetch) {
    const discovery = await ensureService(dataHome);
    if (!discovery) return null;
    const token = readInstallToken(dataHome, env.JIUWEN_MEMORY_INSTALL, env);
    if (!token) return null;
    // A stale discovery file must not send this turn to another instance.
    try {
      const response = await callFetch(`http://127.0.0.1:${discovery.port}/local/status`, {
        method: "POST",
        headers: { authorization: `Bearer ${token}` },
      });
      if (response.ok) {
        const status = await response.json();
        if (status.instance_nonce && status.instance_nonce !== discovery.instance_nonce) {
          return null;
        }
      }
    } catch {
      return null;
    }
    return { discovery, token, callFetch };
  }

  async function assemble(payload) {
    const contexts = parseContexts(payload);
    if (!contexts) return payload;
    const state = await connection(fetchImpl);
    if (!state) return payload;
    const prompt = typeof payload.prompt === "string" ? payload.prompt : "";
    if (!prompt.trim()) return payload;
    const body = buildRecallRequest({
      hostSessionId: String(payload.session_id || payload.sessionId || "dsh"),
      turnId: String(payload.turn_id || payload.turnId || ""),
      prompt,
      project: payload.project,
      duty: payload.duty,
      topK: payload.top_k,
    });
    let result;
    try {
      result = await post(
        `http://127.0.0.1:${state.discovery.port}`,
        state.token,
        "/local/hook/recall",
        body,
        state.callFetch,
        RECALL_TIMEOUT_MS,
      );
    } catch {
      return payload;
    }
    if (!result) return payload;
    const text = renderContext(result.view, result.notice);
    if (!text) return payload;
    contexts.push({ name: CONTEXT_NAME, content: text });
    return payload;
  }

  async function turnEnd(payload) {
    const events = (payload && (payload.events || payload.messages)) || [];
    const { prompt, answer } = pickTurnMessages(events);
    const turnId = String((payload && (payload.turn_id || payload.turnId)) || "");
    const sessionId = String((payload && (payload.session_id || payload.sessionId)) || "dsh");
    if (!prompt || !answer || !turnId) return payload;
    const state = await connection(fetchImpl);
    if (!state) return payload;
    try {
      const steps = completedSteps(events);
      await post(
        `http://127.0.0.1:${state.discovery.port}`,
        state.token,
        "/local/hook/capture",
        {
          ...buildCaptureRequest({ hostSessionId: sessionId, turnId, prompt, answer }),
          ...(steps.length ? {steps} : {}),
        },
        state.callFetch,
      );
    } catch {
      // A failed capture is reported by the service on the next turn, never here.
    }
    return payload;
  }

  return {
    name: CONTEXT_NAME,
    hooks: {
      "system-prompt/assemble": assemble,
      "turn/end": turnEnd,
    },
  };
}

export default createPlugin;
