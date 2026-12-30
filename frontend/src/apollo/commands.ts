import type { NodeCategory } from "./types";

/* ==================================================================== */
/* Hybrid CLI parser                                                     */
/*                                                                       */
/* Pure: text in, intent out. The store is what turns an intent into a   */
/* side effect, so every command can be tested without a DOM.            */
/* ==================================================================== */

export type ParsedCommand =
  | { kind: "spawn"; type: NodeCategory; name: string }
  | { kind: "dispatch"; nodeId: string; payload: Record<string, unknown> }
  | { kind: "failover-simulate" }
  | { kind: "router-status" }
  | { kind: "config-set"; key: string; value: string | number | boolean; raw: string }
  | { kind: "sandbox-exec"; command: string }
  | { kind: "note"; text: string }
  | { kind: "vault-search"; query: string }
  | { kind: "clear" }
    | { kind: "agent"; command: string }
  | { kind: "runs" }
  | { kind: "tasks" }
  | { kind: "undo"; steps: number }
  | { kind: "retry"; branch?: string }
  | { kind: "abort"; reason: string }
  | { kind: "approvals" }
  | { kind: "approve"; ticketId: string }
  | { kind: "reject"; ticketId: string; reason: string }
  | { kind: "deny" }
  | { kind: "stop" }
  | { kind: "stopall" }
  | { kind: "resume"; pin: string }
  | { kind: "help" }
  | { kind: "unknown"; input: string }
  | { kind: "error"; message: string; hint?: string };

export const COMMANDS = [
  { command: "/spawn", usage: "/spawn <type> <name>", detail: "Lymp mitosis: grow a new neural node" },
  { command: "/dispatch", usage: "/dispatch <node_id> <json>", detail: "fire an axon impulse from Apollo" },
  { command: "/failover", usage: "/failover simulate", detail: "drain the primary quota, hot-swap to FreeLLMAPI" },
  { command: "/router", usage: "/router status", detail: "providers, pool estimates, score ranking" },
  { command: "/config", usage: "/config set <key> <value>", detail: "mutate Apollo runtime parameters" },
  { command: "/sandbox", usage: "/sandbox exec <cmd>", detail: "run a read-only command in the sandbox jail" },
  { command: "/note", usage: "/note <text>", detail: "save a note to the vault inbox (works with dictation)" },
  { command: "/vault", usage: "/vault <search>", detail: "search the Obsidian vault" },
  { command: "/clear", usage: "/clear", detail: "flush terminal history" },
    { command: "/agent", usage: "/agent", detail: "list Kanban workers" },
  { command: "/tasks", usage: "/tasks", detail: "Agentenaufgaben mit echtem Ergebnis oder Fehlerstatus" },
  { command: "/runs", usage: "/runs", detail: "list recent agent runs" },
  { command: "/undo", usage: "/undo [steps]", detail: "move the session head back 1-50 turns (nodes stay)" },
  { command: "/retry", usage: "/retry [branch]", detail: "branch from the parent of the head and switch to it" },
  { command: "/abort", usage: "/abort <reason>", detail: "abort the session's running work (local and backend)" },
  { command: "/approvals", usage: "/approvals", detail: "list pending tool approvals of this session" },
  { command: "/approve", usage: "/approve <ticket-id>", detail: "approve one pending tool call" },
  { command: "/reject", usage: "/reject <ticket-id> [reason]", detail: "reject one pending tool call" },
  { command: "/deny", usage: "/deny", detail: "deny pending action" },
  { command: "/stop", usage: "/stop", detail: "emergency stop" },
  { command: "/stopall", usage: "/stopall", detail: "emergency stop all runs" },
  { command: "/resume", usage: "/resume <pin>", detail: "resume operations" },
  { command: "/help", usage: "/help", detail: "list commands" },
] as const;

export const QUICK_COMMANDS = [
  { label: "/spawn inference", tone: "cyan" },
  { label: "/failover simulate", tone: "amber" },
  { label: "/router status", tone: "emerald" },
  { label: "/sandbox exec ls", tone: "slate" },
] as const;

const CATEGORY_ALIASES: Record<string, NodeCategory> = {
  orchestrator: "ORCHESTRATOR",
  orch: "ORCHESTRATOR",
  router: "FREELLM_ROUTER",
  freellm: "FREELLM_ROUTER",
  llm: "FREELLM_ROUTER",
  sandbox: "SANDBOX",
  exec: "SANDBOX",
  mcp: "MCP_WORKER",
  worker: "MCP_WORKER",
  data: "DATA_STREAM",
  stream: "DATA_STREAM",
  inference: "INFERENCE",
  infer: "INFERENCE",
  model: "INFERENCE",
  memory: "MEMORY",
  vault: "MEMORY",
};

export const MUTABLE_CONFIG_KEYS = [
  "temperature",
  "maxTokens",
  "primaryQuotaPercent",
  "primaryModel",
  "executionPolicy",
  "allowDynamicNodeSpawn",
  "allowAppMutation",
  "systemDirective",
] as const;

export type MutableConfigKey = (typeof MUTABLE_CONFIG_KEYS)[number];

const BOOLEAN_KEYS = new Set(["allowDynamicNodeSpawn", "allowAppMutation"]);
const NUMBER_KEYS: Record<string, { min: number; max: number; integer?: boolean }> = {
  temperature: { min: 0, max: 2 },
  maxTokens: { min: 256, max: 1_000_000, integer: true },
  primaryQuotaPercent: { min: 0, max: 100 },
};
const POLICIES = new Set(["AUTONOMOUS", "CONSERVATIVE", "SANDBOX_STRICT"]);
/* Same character classes as the server routes: anything else never reaches the proxy. */
const TICKET_PATTERN = /^[A-Za-z0-9_.:-]{1,128}$/;
const BRANCH_PATTERN = /^[A-Za-z0-9_.-]{1,64}$/;

function levenshtein(a: string, b: string): number {
  if (a === b) return 0;
  const prev = Array.from({ length: b.length + 1 }, (_, i) => i);
  for (let i = 1; i <= a.length; i++) {
    let diagonal = prev[0];
    prev[0] = i;
    for (let j = 1; j <= b.length; j++) {
      const temp = prev[j];
      prev[j] = Math.min(prev[j] + 1, prev[j - 1] + 1, diagonal + (a[i - 1] === b[j - 1] ? 0 : 1));
      diagonal = temp;
    }
  }
  return prev[b.length];
}

/** Nearest command name, used for "did you mean" hints. */
export function suggestCommand(token: string): string | null {
  const normalized = token.toLowerCase();
  let best: { name: string; distance: number } | null = null;
  for (const entry of COMMANDS) {
    const distance = levenshtein(normalized, entry.command);
    if (!best || distance < best.distance) best = { name: entry.command, distance };
  }
  return best && best.distance <= 3 ? best.name : null;
}

function splitHead(text: string): [string, string] {
  const trimmed = text.trim();
  const match = /^(\S+)\s*([\s\S]*)$/.exec(trimmed);
  if (!match) return ["", ""];
  return [match[1].toLowerCase(), match[2].trim()];
}

/** Coerce a CLI string to the type the configuration key expects. */
export function coerceConfigValue(
  key: string,
  raw: string,
): { ok: true; value: string | number | boolean } | { ok: false; message: string } {
  const text = raw.trim();
  if (!(MUTABLE_CONFIG_KEYS as readonly string[]).includes(key)) {
    return {
      ok: false,
      message: `unknown key '${key}' — allowed: ${MUTABLE_CONFIG_KEYS.join(", ")}`,
    };
  }
  if (BOOLEAN_KEYS.has(key)) {
    if (/^(true|on|1|yes)$/i.test(text)) return { ok: true, value: true };
    if (/^(false|off|0|no)$/i.test(text)) return { ok: true, value: false };
    return { ok: false, message: `${key} expects true|false, got '${text}'` };
  }
  if (key === "executionPolicy") {
    const upper = text.toUpperCase().replace(/-/g, "_");
    if (POLICIES.has(upper)) return { ok: true, value: upper };
    return { ok: false, message: `executionPolicy expects ${[...POLICIES].join(" | ")}` };
  }
  if (key === "primaryModel" || key === "systemDirective") {
    if (!text) return { ok: false, message: `${key} must not be empty` };
    return { ok: true, value: text };
  }
  const bounds = NUMBER_KEYS[key];
  const value = Number(text);
  if (!bounds) {
    if (!Number.isFinite(value)) return { ok: false, message: `${key} expects a number` };
    return { ok: true, value };
  }
  if (!Number.isFinite(value)) return { ok: false, message: `${key} expects a number, got '${text}'` };
  if (bounds.integer && !Number.isInteger(value)) {
    return { ok: false, message: `${key} must be an integer` };
  }
  if (value < bounds.min || value > bounds.max) {
    return { ok: false, message: `${key} must be between ${bounds.min} and ${bounds.max}` };
  }
  return { ok: true, value };
}

export function parseCommand(input: string): ParsedCommand {
  const text = input.trim();
  if (!text) return { kind: "error", message: "empty command" };
  if (!text.startsWith("/")) return { kind: "unknown", input: text };

  const [head, rest] = splitHead(text);
  switch (head) {
    case "/spawn": {
      const [typeToken = "", ...nameParts] = rest.split(/\s+/).filter(Boolean);
      const type = CATEGORY_ALIASES[typeToken.toLowerCase()];
      if (!typeToken) {
        return { kind: "error", message: "/spawn needs a node type", hint: "e.g. /spawn inference Vision Cortex" };
      }
      if (!type) {
        return {
          kind: "error",
          message: `unknown node type '${typeToken}'`,
          hint: `types: ${[...new Set(Object.keys(CATEGORY_ALIASES))].join(", ")}`,
        };
      }
      const name = nameParts.join(" ").trim() || `${typeToken} node`;
      return { kind: "spawn", type, name };
    }
    case "/dispatch": {
      const [nodeId = "", ...payloadParts] = rest.split(/\s+/);
      if (!nodeId) {
        return { kind: "error", message: "/dispatch needs a node id", hint: "e.g. /dispatch node-mcp {\"tool\":\"fetch\"}" };
      }
      const rawPayload = rest.slice(nodeId.length).trim();
      if (!rawPayload) return { kind: "dispatch", nodeId, payload: {} };
      let parsed: unknown;
      try {
        parsed = JSON.parse(rawPayload);
      } catch {
        return { kind: "error", message: "payload is not valid JSON", hint: 'e.g. {"tool":"fetch","url":"…"}' };
      }
      if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
        return { kind: "error", message: "payload must be a JSON object" };
      }
      return { kind: "dispatch", nodeId, payload: parsed as Record<string, unknown> };
    }
    case "/failover": {
      if (/^simulate$/i.test(rest) || rest === "") return { kind: "failover-simulate" };
      return { kind: "error", message: "usage: /failover simulate" };
    }
    case "/router": {
      if (/^status$/i.test(rest) || rest === "") return { kind: "router-status" };
      return { kind: "error", message: "usage: /router status" };
    }
    case "/config": {
      const [verb = "", key = "", ...valueParts] = rest.split(/\s+/);
      if (verb.toLowerCase() !== "set" || !key) {
        return { kind: "error", message: "usage: /config set <key> <value>", hint: MUTABLE_CONFIG_KEYS.join(", ") };
      }
      const raw = valueParts.join(" ");
      const coerced = coerceConfigValue(key, raw);
      if (!coerced.ok) return { kind: "error", message: coerced.message };
      return { kind: "config-set", key, value: coerced.value, raw };
    }
    case "/sandbox": {
      const [verb = "", ...cmdParts] = rest.split(/\s+/);
      const command = cmdParts.join(" ").trim();
      if (verb.toLowerCase() !== "exec" || !command) {
        return { kind: "error", message: "usage: /sandbox exec <cmd>", hint: "read-only allowlist: pwd, ls, cat, echo, date, whoami" };
      }
      return { kind: "sandbox-exec", command };
    }
    case "/note":
      if (!rest) return { kind: "error", message: "usage: /note <text>", hint: "dictate into the input after typing /note" };
      return { kind: "note", text: rest };
    case "/vault":
      if (!rest) return { kind: "error", message: "usage: /vault <search>" };
      return { kind: "vault-search", query: rest };
    case "/clear":
      return { kind: "clear" };
    case "/agent":
      return { kind: "agent", command: rest };
    case "/tasks":
      return { kind: "tasks" };
    case "/runs":
      return { kind: "runs" };
    case "/undo": {
      if (!rest) return { kind: "undo", steps: 1 };
      if (!/^\d+$/.test(rest)) return { kind: "error", message: "usage: /undo [steps]", hint: "steps is an integer 1-50" };
      const steps = Number(rest);
      if (steps < 1 || steps > 50) return { kind: "error", message: "/undo steps must be between 1 and 50" };
      return { kind: "undo", steps };
    }
    case "/retry": {
      if (!rest) return { kind: "retry" };
      if (!BRANCH_PATTERN.test(rest)) {
        return { kind: "error", message: "usage: /retry [branch]", hint: "branch: letters, digits, . _ - (max 64)" };
      }
      return { kind: "retry", branch: rest };
    }
    case "/abort":
      return { kind: "abort", reason: rest || "Abbruch durch Operator" };
    case "/approvals":
      return { kind: "approvals" };
    case "/approve": {
      const [ticketId = "", ...extra] = rest.split(/\s+/).filter(Boolean);
      if (!ticketId || extra.length > 0) return { kind: "error", message: "usage: /approve <ticket-id>", hint: "see /approvals" };
      if (!TICKET_PATTERN.test(ticketId)) return { kind: "error", message: `invalid ticket id '${ticketId}'` };
      return { kind: "approve", ticketId };
    }
    case "/reject": {
      const [ticketId = "", ...reasonParts] = rest.split(/\s+/).filter(Boolean);
      if (!ticketId) return { kind: "error", message: "usage: /reject <ticket-id> [reason]", hint: "see /approvals" };
      if (!TICKET_PATTERN.test(ticketId)) return { kind: "error", message: `invalid ticket id '${ticketId}'` };
      return { kind: "reject", ticketId, reason: reasonParts.join(" ") };
    }
    case "/deny":
      return { kind: "deny" };
    case "/stop":
      return { kind: "stop" };
    case "/stopall":
      return { kind: "stopall" };
    case "/resume":
      return { kind: "resume", pin: rest };
    case "/help":
    case "/?":
      return { kind: "help" };
    default: {
      const suggestion = suggestCommand(head);
      return {
        kind: "error",
        message: `unknown command '${head}'`,
        hint: suggestion ? `did you mean ${suggestion}? (try /help)` : "try /help",
      };
    }
  }
}
