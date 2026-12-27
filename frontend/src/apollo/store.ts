"use client";

import { create } from "zustand";
import {
  NODE_CATEGORY_STYLE,
  POOL_ENDPOINTS,
  POOL_PROVIDERS,
  SEED_CANDIDATES,
  SEED_KEYS,
  SEED_NODES,
} from "./catalog";
import {
  callVault,
  type ChatTask,
  createApolloTask,
  createChatTask,
  type DagView,
  fetchChatTask,
  fetchRuns,
  kanbanRequest,
  type PendingApproval,
  runSandboxCommand,
  runtimeRequest,
  secureKanbanRequest,
  subscribeApprovalStream,
} from "./client";
import {
  COMMANDS,
  coerceConfigValue,
  parseCommand,
  type ParsedCommand,
} from "./commands";
import {
  activeModelOf,
  consumeQuota,
  failover,
  initialRouterState,
  restorePrimary,
  setQuota as setRouterQuota,
  shouldFailover,
  type ModelRef,
  type RouterState,
} from "./engine";
import {
  angleOf,
  hexToRgba,
  mulberry32,
  radialPoint,
  shortId,
  widestGapAngle,
} from "./graph";
import {
  DEFAULT_WEIGHTS,
  formatRouterTable,
  rankCandidates,
  routerSnapshot,
  type Weights,
} from "./routing";
import type { SpeechStatus } from "./dictation";
import { APOLLO_STORAGE_KEY, parseApollo, serializeApollo } from "./persistence";
import type {
  ActiveTask,
  ApolloConfiguration,
  CommandResult,
  Impulse,
  NioNode,
  NodeCategory,
  NodeState,
  OrbState,
  RouterSnapshot,
  TaskStep,
  TerminalLogEntry,
  TerminalMode,
  Vesicle,
} from "./types";

/* ==================================================================== */
/* Types                                                                 */
/* ==================================================================== */

export type LogEntry = TerminalLogEntry & {
  simulated?: boolean;
  detail?: string;
  data?: Record<string, unknown>;
};

/** `failoverCount` dates the answer: it tells whether it predates the last swap. */
export type AnsweredModel = ModelRef & { failoverCount: number };

const MAX_ENTRIES = 400;

/** Eine Sitzung pro Deck: DAG-Lineage und Freigaben hängen an dieser ID. */
export const DEFAULT_SESSION_ID = "apollo-deck";

/** Wartet `ms`, bricht aber sofort ab, sobald das Signal auslöst. */
function sleepUnless(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    if (signal.aborted) {
      resolve();
      return;
    }
    const done = () => {
      clearTimeout(timer);
      signal.removeEventListener("abort", done);
      resolve();
    };
    const timer = setTimeout(done, ms);
    signal.addEventListener("abort", done, { once: true });
  });
}

export interface ApolloStore {
  config: ApolloConfiguration;
  /* control plane (Phase 4) */
  sessionId: string;
  activeBranch: string | null;
  headTurnId: string | null;
  dagLineage: DagView["lineage"] | null;
  pendingApprovals: PendingApproval[];
  router: RouterState;
  /** Who really answered the last turn, as the live endpoint reported it. */
  answered: AnsweredModel | null;
  nodes: NioNode[];
  vesicles: Vesicle[];
  impulses: Impulse[];
  orbState: OrbState;
  orbSince: number;
  speech: SpeechStatus;
  flare: { angle: number; startedAt: number } | null;
  task: ActiveTask | null;
  entries: LogEntry[];
  deckOpen: boolean;
  terminalOpen: boolean;
  terminalMode: TerminalMode;
  busy: boolean;
  bootAt: number;

  /* log */
  log: (entry: Omit<LogEntry, "id" | "timestamp">) => LogEntry;

  /* graph */
  spawnNode: (type: NodeCategory, name: string, options?: { announce?: boolean }) => NioNode | null;
  dispatch: (nodeId: string, payload: Record<string, unknown>) => boolean;
  simulateFailover: (reason?: string) => boolean;
  restorePrimary: () => void;

  /* routing / config */
  setWeights: (weights: Partial<Weights>) => void;
  setQuota: (percent: number) => void;
  applyConfig: (next: ApolloConfiguration) => boolean;
  /** Operator action from the deck: back to the shipped settings, never gated by Apollo's permissions. */
  resetConfig: () => void;
  /** Client only: load saved settings once, then keep them saved. */
  hydrate: () => void;
  toggleProvider: (providerId: string) => void;

  /* terminal */
  prompt: (text: string) => Promise<void>;
  runCommand: (text: string) => Promise<CommandResult>;
  /** Abonniert den Freigabe-Strom (SSE, kein Polling). Gibt die Schließfunktion zurück. */
  startApprovalStream: () => () => void;
  setSpeech: (status: SpeechStatus) => void;
  setDeckOpen: (open: boolean) => void;
  setTerminalOpen: (open: boolean) => void;
  setTerminalMode: (mode: TerminalMode) => void;
  clearTerminal: () => void;
  snapshot: () => RouterSnapshot;
}

/* ==================================================================== */
/* Helpers                                                               */
/* ==================================================================== */

const timers = new Set<ReturnType<typeof setTimeout>>();

function later(ms: number, fn: () => void): void {
  const id = setTimeout(() => {
    timers.delete(id);
    try {
      fn();
    } catch (error) {
      console.error("[apollo] timer failed", error);
    }
  }, ms);
  timers.add(id);
  if (timers.size > 400) {
    const oldest = timers.values().next().value;
    if (oldest !== undefined) {
      clearTimeout(oldest);
      timers.delete(oldest);
    }
  }
}

/** Chat answers come from the Kanban worker; poll its task, never longer than this. */
const CHAT_POLL_MS = 1500;
const CHAT_TASK_TIMEOUT_MS = 180_000;

const stamp = () => new Date().toISOString().slice(11, 23);
let counter = 0;
const id = (prefix: string) => `${prefix}-${(++counter).toString(36)}${shortId()}`;

export const DEFAULT_CONFIG: ApolloConfiguration = {
  primaryModel: "Claude Sonnet 4.5",
  primaryQuotaPercent: 82,
  failoverThresholdPercent: 0,
  temperature: 0.4,
  maxTokens: 32_000,
  executionPolicy: "AUTONOMOUS",
  allowDynamicNodeSpawn: true,
  allowAppMutation: true,
  allowSandboxShell: true,
  freeLLMRouting: {
    enabled: true,
    endpointUrl: process.env.NEXT_PUBLIC_APOLLO_ENDPOINT_URL?.trim() ?? "",
    weights: { ...DEFAULT_WEIGHTS },
    enableContextHandoffNote: true,
    providers: SEED_KEYS.map((key) => ({ ...key })),
    fallbackChain: SEED_CANDIDATES.map((candidate) => ({ ...candidate })),
  },
  activeMcpServers: ["tradingview", "filesystem", "neu-limb"],
  systemDirective:
    "Operate as NIO's Apollo core: decompose the objective, dispatch only to nodes that can produce evidence, keep the context handoff note under 900 characters, and synthesise results instead of opinions.",
};

const SEED_NODE_IDS: ReadonlySet<string> = new Set(SEED_NODES.map((seed) => seed.id));

let hydrated = false;

function readSavedState(): string | null {
  try {
    return window.localStorage.getItem(APOLLO_STORAGE_KEY);
  } catch {
    return null;
  }
}

function writeSavedState(value: string) {
  try {
    window.localStorage.setItem(APOLLO_STORAGE_KEY, value);
  } catch {
    /* Blocked storage only costs persistence; the session keeps working. */
  }
}

const INITIAL_NODES: NioNode[] = SEED_NODES.map((seed) => ({
  id: seed.id,
  label: seed.label,
  category: seed.category,
  state: "IDLE",
  position: radialPoint(seed.angle),
  metrics: { latencyMs: seed.latencyMs, load: seed.load, activeProvider: seed.provider },
  lastOutput: undefined,
}));

/* -- prompt heuristics ------------------------------------------------- */
const ROUTES: Array<{ category: NodeCategory; pattern: RegExp }> = [
  { category: "MEMORY", pattern: /memory|recall|remember|context|history|handoff/i },
  { category: "SANDBOX", pattern: /sandbox|exec|build|compile|test|run\b|shell/i },
  { category: "DATA_STREAM", pattern: /market|news|stream|fetch|http|price|feed|data/i },
  { category: "FREELLM_ROUTER", pattern: /router|provider|quota|model|failover|token|llm/i },
  { category: "MCP_WORKER", pattern: /mcp|tool|browser|playwright|scrape|search/i },
];

export function routeFor(prompt: string): NodeCategory {
  for (const route of ROUTES) if (route.pattern.test(prompt)) return route.category;
  return "INFERENCE";
}

function pickNode(nodes: readonly NioNode[], category: NodeCategory): NioNode | null {
  const candidates = nodes.filter((n) => n.state !== "LYMP_SPAWNING");
  return candidates.find((n) => n.category === category) ?? candidates.find((n) => n.category === "INFERENCE") ?? candidates[0] ?? null;
}

function preview(value: unknown, max = 220): string {
  let text: string;
  try {
    text = typeof value === "string" ? value : JSON.stringify(value);
  } catch {
    text = String(value);
  }
  text = text ?? "";
  return text.length > max ? `${text.slice(0, max)}…` : text;
}

/* ==================================================================== */
/* Store                                                                 */
/* ==================================================================== */

export const useApolloStore = create<ApolloStore>()((set, get) => {
  /* Laufender Chat-Turn: `/abort` bricht ihn lokal per AbortController ab. */
  let inFlight: AbortController | null = null;
  const applyDag = (view: DagView) =>
    set({ dagLineage: view.lineage, activeBranch: view.lineage.branch_name, headTurnId: view.lineage.head_turn_id });

  const push = (draft: Omit<LogEntry, "id" | "timestamp">): LogEntry => {
    const entry: LogEntry = { ...draft, id: id("log"), timestamp: stamp() };
    set((state) => ({ entries: [...state.entries.slice(-(MAX_ENTRIES - 1)), entry] }));
    return entry;
  };

  const setOrb = (state: OrbState, holdMs = 0) => {
    const since = Date.now();
    set({ orbState: state, orbSince: since });
    if (holdMs > 0) {
      later(holdMs, () => {
        if (get().orbSince === since) set({ orbState: "IDLE" });
      });
    }
  };

  const impulse = (
    nodeId: string,
    kind: Impulse["kind"],
    direction: Impulse["direction"],
    durationMs: number,
    label?: string,
    payload?: Record<string, unknown>,
  ) => {
    const packet: Impulse = {
      id: id("imp"),
      nodeId,
      kind,
      direction,
      startedAt: Date.now(),
      durationMs,
      label,
      payload,
    };
    set((state) => ({ impulses: [...state.impulses.slice(-24), packet] }));
    later(durationMs + 120, () => {
      set((state) => ({ impulses: state.impulses.filter((p) => p.id !== packet.id) }));
    });
    return packet;
  };

  const setNode = (nodeId: string, patch: Partial<NioNode>) => {
    set((state) => ({
      nodes: state.nodes.map((node) => (node.id === nodeId ? { ...node, ...patch } : node)),
    }));
  };

  const setNodeState = (nodeId: string, nodeState: NodeState) => setNode(nodeId, { state: nodeState });

  /** Position of a node in unit-ellipse space, for flare angles. */
  const angleTo = (nodeId: string) => {
    const node = get().nodes.find((n) => n.id === nodeId);
    if (!node) return 0;
    return angleOf({ x: 0, y: 0 }, node.position);
  };

  const runFailover = (reason?: string): boolean => {
    const state = get();
    if (!state.config.freeLLMRouting.enabled) {
      push({
        origin: "FREELLM_ROUTER",
        level: "WARN",
        message: "Failover requested but FreeLLMAPI routing is disabled in the deck.",
      });
      return false;
    }
    const outcome = failover(state.router, {
      weights: state.config.freeLLMRouting.weights,
      task: state.task,
      reason,
      directive: state.config.systemDirective,
      handoffNote: state.config.freeLLMRouting.enableContextHandoffNote,
    });
    if (!outcome.switched || !outcome.to) {
      set({ router: outcome.state });
      push({
        origin: "FREELLM_ROUTER",
        level: "ERROR",
        message: `Failover failed: ${outcome.reason}. No free candidate left — the pool is exhausted.`,
      });
      setOrb("ERROR", 2600);
      return false;
    }

    set({ router: outcome.state });
    setOrb("FAILOVER_SWITCH", 2000);
    push({
      origin: "FREELLM_ROUTER",
      level: "FAILOVER",
      message: `Primary quota exhausted (0% · 429). Hot-swapping ${outcome.from.name} → ${outcome.to.name} (${outcome.to.provider}).`,
      activeModel: outcome.to.name,
      data: {
        from: outcome.from,
        to: outcome.to,
        reason: outcome.reason,
        failoverCount: outcome.state.failoverCount,
      },
    });
    if (outcome.note) {
      push({
        origin: "FREELLM_ROUTER",
        level: "FAILOVER",
        message: `Context handoff note attached (${outcome.note.length} chars).`,
        activeModel: outcome.to.name,
        handoffNote: outcome.note,
      });
    }

    const routerNode = get().nodes.find((n) => n.category === "FREELLM_ROUTER");
    if (routerNode) {
      impulse(routerNode.id, "failover", "orbit-to-node", 1500, "context handoff");
      setNodeState(routerNode.id, "PROCESSING");
      later(700, () => {
        setNode(routerNode.id, {
          state: "COMPLETED",
          metrics: { ...(routerNode.metrics ?? { latencyMs: 0, load: 0 }), activeProvider: outcome.to?.name },
          lastOutput: { mode: "FAILOVER", candidate: outcome.to?.id },
        });
      });
      later(2200, () => setNodeState(routerNode.id, "IDLE"));
    }
    later(2000, () => setOrb("IDLE"));
    return true;
  };

  return {
    config: DEFAULT_CONFIG,
    router: initialRouterState(DEFAULT_CONFIG.primaryModel, DEFAULT_CONFIG.freeLLMRouting.fallbackChain, 82),
    answered: null,
    nodes: INITIAL_NODES,
    vesicles: [],
    impulses: [],
    orbState: "IDLE",
    orbSince: Date.now(),
    speech: "idle",
    flare: null,
    task: null,
    entries: [],
    deckOpen: false,
    terminalOpen: false,
    terminalMode: "unified",
    busy: false,
    bootAt: Date.now(),
    sessionId: DEFAULT_SESSION_ID,
    activeBranch: null,
    headTurnId: null,
    dagLineage: null,
    pendingApprovals: [],

    log: push,

    spawnNode: (type, name, options) => {
      const state = get();
      if (!state.config.allowDynamicNodeSpawn) {
        push({
          origin: "NIO_CORE",
          level: "WARN",
          message: "Spawn blocked: 'Allow dynamic Lymp node spawning' is off in the deck.",
        });
        return null;
      }
      const angle = widestGapAngle(state.nodes.map((node) => angleOf({ x: 0, y: 0 }, node.position)));
      const position = radialPoint(angle);
      const node: NioNode = {
        id: id(`node-${type.slice(0, 5).toLowerCase()}`),
        label: name,
        category: type,
        state: "LYMP_SPAWNING",
        position,
        metrics: { latencyMs: 0, load: 0 },
      };
      const duration = 1250;
      const vesicle: Vesicle = {
        id: id("ves"),
        nodeId: node.id,
        from: { x: 0, y: 0 },
        to: position,
        startedAt: Date.now(),
        durationMs: duration,
        hue: NODE_CATEGORY_STYLE[type].color,
      };

      set({
        nodes: [...state.nodes, node],
        vesicles: [...state.vesicles, vesicle],
      });
      if (options?.announce !== false) {
        push({
          origin: "NIO_CORE",
          level: "DISPATCH",
          message: `LYMP mitosis · ${NODE_CATEGORY_STYLE[type].label} "${name}" budding from the Apollo membrane.`,
          data: { nodeId: node.id, category: type, angle: Number(angle.toFixed(3)) },
        });
      }
      setOrb("DISPATCHING", 900);
      set({ flare: { angle, startedAt: Date.now() } });

      later(duration, () => {
        set((s) => ({ vesicles: s.vesicles.filter((v) => v.id !== vesicle.id) }));
        const latency = 24 + Math.round(mulberry32(counter + 7)() * 90);
        setNode(node.id, {
          state: "IDLE",
          metrics: { latencyMs: latency, load: 0.04 + mulberry32(counter + 11)() * 0.2 },
        });
        impulse(node.id, "handshake", "node-to-orbit", 900, "handshake");
        push({
          origin: "NIO_CORE",
          level: "INFO",
          message: `Crystallised "${name}" · axon locked · handshake ${latency} ms.`,
          data: { nodeId: node.id },
        });
      });
      return node;
    },

    dispatch: (requestedId, payload) => {
      const nodes = get().nodes;
      // The footer chips say "router"; the ids say "node-router". Accept both.
      const node = nodes.find((n) => n.id === requestedId || n.id === `node-${requestedId}`);
      if (!node) {
        push({
          origin: "NIO_CORE",
          level: "ERROR",
          message: `Dispatch failed: no node '${requestedId}'.`,
          detail: `valid ids: ${nodes.map((n) => n.id).join(", ")}`,
        });
        setOrb("ERROR", 1600);
        return false;
      }
      const nodeId = node.id;
      if (node.state === "LYMP_SPAWNING") {
        push({
          origin: "NIO_CORE",
          level: "WARN",
          message: `Node "${node.label}" is still crystallising; dispatch queued after mitosis.`,
        });
      }
      const angle = angleTo(nodeId);
      set({ flare: { angle, startedAt: Date.now() } });
      setOrb("DISPATCHING", 1200);
      impulse(nodeId, "outbound", "orbit-to-node", 950, "tool call", payload);
      setNodeState(nodeId, "PROCESSING");
      push({
        origin: "MCP_SANDBOX",
        level: "DISPATCH",
        message: `[MCP_TOOL_CALL] Apollo → ${node.label}`,
        activeModel: activeModelOf(get().router).name,
        data: { nodeId, category: node.category, payload },
      });

      later(950, () => {
        if (!get().nodes.some((n) => n.id === nodeId)) return;
        setNodeState(nodeId, "STREAMING");
        push({
          origin: "NIO_CORE",
          level: "INFO",
          message: `[NODE_DISPATCH] ${node.label} streaming partial output…`,
          data: { nodeId },
        });
      });
      later(1750, () => {
        if (!get().nodes.some((n) => n.id === nodeId)) return;
        const latency = 40 + Math.round(mulberry32(counter + 3)() * 160);
        setNode(nodeId, {
          state: "COMPLETED",
          lastOutput: { ok: true, payload, latencyMs: latency },
          metrics: {
            latencyMs: latency,
            load: 0.2 + mulberry32(counter + 5)() * 0.6,
            activeProvider: activeModelOf(get().router).name,
          },
        });
        impulse(nodeId, "inbound", "node-to-orbit", 900, "result", payload);
        setOrb("SYNTHESIZING", 1600);
        push({
          origin: "MCP_SANDBOX",
          level: "INFO",
          message: `${node.label} returned ${preview(payload, 80)} · ${latency} ms`,
          data: { nodeId, latencyMs: latency },
        });
      });
      later(3200, () => {
        const current = get().nodes.find((n) => n.id === nodeId);
        if (current?.state === "COMPLETED") setNodeState(nodeId, "IDLE");
      });
      return true;
    },

    simulateFailover: (reason) => runFailover(reason),

    restorePrimary: () => {
      const state = get();
      const next = restorePrimary(state.router, 100);
      // Same rule as setQuota: the reset belongs to the router, not to config.
      set({ router: next });
      push({
        origin: "FREELLM_ROUTER",
        level: "INFO",
        message: `Primary quota reset to 100% · ${next.primaryModel} is back in front of the pool.`,
      });
    },

    setWeights: (patch) => {
      const state = get();
      const weights = { ...state.config.freeLLMRouting.weights, ...patch };
      const chain = rankCandidates(state.config.freeLLMRouting.fallbackChain, weights);
      set({
        config: {
          ...state.config,
          freeLLMRouting: { ...state.config.freeLLMRouting, weights, fallbackChain: chain },
        },
      });
    },

    setQuota: (percent) => {
      // Router only. Quota is runtime state: mirroring it into `config` gave the
      // deck a new config object on every tick, which re-seeded its draft (so a
      // slider move silently discarded unsaved edits) and made fast key-repeat
      // nesting-dive React's update limit.
      set((state) => ({ router: setRouterQuota(state.router, percent) }));
    },

    applyConfig: (next) => {
      const state = get();
      if (!state.config.allowAppMutation) {
        push({
          origin: "NIO_CORE",
          level: "WARN",
          message: "Hot-reload refused: 'Allow Apollo to mutate NIO UI state' is off.",
        });
        return false;
      }
      const chain = rankCandidates(next.freeLLMRouting.fallbackChain, next.freeLLMRouting.weights);
      const router: RouterState = {
        ...state.router,
        primaryModel: next.primaryModel,
        // Quota is runtime state, not configuration: hot-reloading the deck must
        // never rewind a drained primary (or refill an exhausted one).
        primaryQuotaPercent: state.router.primaryQuotaPercent,
        chain,
        mode: state.router.mode === "PRIMARY" ? "PRIMARY" : state.router.mode,
      };
      set({
        config: { ...next, freeLLMRouting: { ...next.freeLLMRouting, fallbackChain: chain } },
        router,
      });
      setOrb("SYNTHESIZING", 1400);
      push({
        origin: "APOLLO",
        level: "INFO",
        message: `Configuration applied · primary ${next.primaryModel} · temperature ${next.temperature.toFixed(2)} · policy ${next.executionPolicy} · routing ${next.freeLLMRouting.enabled ? "on" : "off"}.`,
        activeModel: activeModelOf(router).name,
        data: { weights: next.freeLLMRouting.weights, threshold: next.failoverThresholdPercent },
      });
      return true;
    },

    resetConfig: () => {
      const config = structuredClone(DEFAULT_CONFIG);
      const chain = rankCandidates(config.freeLLMRouting.fallbackChain, config.freeLLMRouting.weights);
      set((state) => ({
        config,
        router: { ...state.router, primaryModel: config.primaryModel, chain },
        nodes: state.nodes.filter((node) => SEED_NODE_IDS.has(node.id)),
      }));
      push({
        origin: "NIO_CORE",
        level: "INFO",
        message: "Deck reset to defaults · spawned nodes removed.",
      });
    },

    hydrate: () => {
      if (hydrated) return;
      hydrated = true;
      const saved = parseApollo(readSavedState(), DEFAULT_CONFIG);
      if (saved) {
        const chain = rankCandidates(saved.config.freeLLMRouting.fallbackChain, saved.config.freeLLMRouting.weights);
        set((state) => ({
          config: saved.config,
          router: { ...state.router, primaryModel: saved.config.primaryModel, chain },
          nodes: [...state.nodes, ...saved.nodes.filter((node) => !state.nodes.some((n) => n.id === node.id))],
        }));
      }
      let last = serializeApollo(get().config, get().nodes, SEED_NODE_IDS);
      useApolloStore.subscribe((state) => {
        const next = serializeApollo(state.config, state.nodes, SEED_NODE_IDS);
        if (next === last) return;
        last = next;
        writeSavedState(next);
      });
    },

    toggleProvider: () => {
      push({ origin: "FREELLM_ROUTER", level: "WARN", message: "Providerstatus ist serverseitig gemessen und kann nicht im Browser umgeschaltet werden." });
    },

    prompt: async (text) => {
      const promptText = text.trim();
      if (!promptText || get().busy) return;
      push({ origin: "USER", level: "CHAT", message: promptText });
      const task: ActiveTask = {
        id: id("task"), label: promptText.slice(0, 72), prompt: promptText,
        startedAt: Date.now(), completed: [], pending: [],
        steps: [{ id: "kanban", label: "Kanban-Aufgabe für den Apollo-Worker", status: "RUNNING" }],
      };
      set({ busy: true, task });
      setOrb("THINKING");
      const controller = new AbortController();
      inFlight = controller;
      try {
        /* Chat runs as a Kanban task: the dispatcher hands it to the worker with
           the `apollo` skill, and its real result (or block reason) comes back here. */
        const created = await createChatTask(promptText, controller.signal);
        if (!created.ok || !created.data) throw new Error(created.error ?? "task_not_created");
        const { id: taskId, board_id: boardId } = created.data;
        push({ origin: "NIO_CORE", level: "INFO", message: `Kanban-Aufgabe ${taskId} angelegt, wartet auf den Apollo-Worker.` });
        const deadline = Date.now() + CHAT_TASK_TIMEOUT_MS;
        let done: ChatTask | undefined;
        while (Date.now() < deadline) {
          await sleepUnless(CHAT_POLL_MS, controller.signal);
          if (controller.signal.aborted) throw new DOMException("aborted", "AbortError");
          const polled = await fetchChatTask(boardId, taskId, controller.signal);
          if (!polled.ok || !polled.data) throw new Error(polled.error ?? "task_lost");
          if (polled.data.status === "completed" || polled.data.status === "blocked") { done = polled.data; break; }
        }
        if (!done) throw new Error(`Aufgabe ${taskId} nach ${CHAT_TASK_TIMEOUT_MS / 1000} s nicht fertig. Läuft der Apollo-Worker? Status mit /tasks`);
        if (done.status === "blocked") throw new Error(`Aufgabe ${taskId} blockiert: ${done.block_reason || "ohne Grund"}`);
        const text = done.result_payload?.text?.trim();
        if (!text) throw new Error(`Aufgabe ${taskId} ohne Antworttext abgeschlossen`);
        // An answer without a reported model leaves the slot empty: the
        // display falls back to the routed name rather than a stale one.
        const reported = done.result_payload?.model?.trim();
        set({
          answered: reported
            ? { id: "answered", name: reported, provider: done.result_payload?.provider?.trim() ?? "", failoverCount: get().router.failoverCount }
            : null,
        });
        push({ origin: "APOLLO", level: "CHAT", message: text, activeModel: done.result_payload?.model,
          data: { provider: done.result_payload?.provider, taskId } });
        set({ task: { ...task, steps: [{ ...task.steps[0], status: "DONE" }], completed: [`Aufgabe ${taskId} erledigt`] } });
        setOrb("SYNTHESIZING", 1100);
      } catch (error) {
        set({ answered: null });
        set({ task: { ...task, steps: [{ ...task.steps[0], status: "FAILED" }] } });
        if (controller.signal.aborted) {
          push({ origin: "APOLLO", level: "WARN", message: "[ABORTED_CLEAN] Chat-Aufgabe lokal abgebrochen." });
          setOrb("IDLE");
        } else {
          push({ origin: "APOLLO", level: "ERROR", message: `Chat-Aufgabe fehlgeschlagen: ${error instanceof Error ? error.message : "network_error"}. Kein Simulationsersatz.` });
          setOrb("ERROR");
        }
      } finally {
        if (inFlight === controller) inFlight = null;
        set({ busy: false });
      }
    },

    /* Dictation colours an idle orb only: a running turn keeps its own state. */
    setSpeech: (status) => {
      set({ speech: status });
      const orb = get().orbState;
      if (status === "listening" && orb === "IDLE") setOrb("LISTENING");
      else if (status !== "listening" && orb === "LISTENING") setOrb("IDLE");
    },

    runCommand: async (text) => {
      const parsed: ParsedCommand = parseCommand(text);
      const state = get();
      const entries: CommandResult["entries"] = [];
      const emit = (origin: LogEntry["origin"], level: LogEntry["level"], message: string, extra: Partial<LogEntry> = {}) => {
        const entry = push({ origin, level, message, ...extra });
        entries.push({
          origin: entry.origin,
          level: entry.level,
          message: entry.message,
          activeModel: entry.activeModel,
          handoffNote: entry.handoffNote,
          ...(entry.vault ? { vault: entry.vault } : {}),
        });
      };

      switch (parsed.kind) {
        case "spawn": {
          emit("APOLLO", "INFO", `[SPAWN] Creating task via Kanban API`);

          const spawnRes = await createApolloTask(
            `Spawn ${parsed.type} ${parsed.name}`,
            JSON.stringify({ type: parsed.type, name: parsed.name }),
          );

          if (!spawnRes.ok) {
             emit("APOLLO", "ERROR", `[SPAWN] Failed: ${spawnRes.error}`);
             return { ok: false, entries };
          }
          emit("APOLLO", "INFO", `Agentenaufgabe ${spawnRes.data?.id} angelegt. Ausführung/Fehler mit /tasks prüfen.`);
          const node = get().spawnNode(parsed.type, parsed.name);
          return { ok: node !== null, entries, data: node ? { nodeId: node.id } : undefined };
        }
        case "dispatch": {
          emit("APOLLO", "INFO", `[DISPATCH] Dispatching task via Kanban API`);
          const taskRes = await createApolloTask("Apollo Dispatch", JSON.stringify(parsed.payload));

          if (!taskRes.ok) {
             emit("APOLLO", "ERROR", `[DISPATCH] Failed: ${taskRes.error}`);
             return { ok: false, entries };
          }

          emit("APOLLO", "INFO", `Agentenaufgabe ${taskRes.data?.id} angelegt. Ausführung/Fehler mit /tasks prüfen.`);
          const ok = get().dispatch(parsed.nodeId, parsed.payload);
          return { ok, entries, data: { nodeId: parsed.nodeId } };
        }
        case "failover-simulate": {
          const before = get().router;
          const ok = runFailover("operator simulated 429 on the primary endpoint");
          return {
            ok,
            entries,
            data: {
              switched: ok,
              from: activeModelOf(before).name,
              to: activeModelOf(get().router).name,
            },
          };
        }
        case "router-status": {
          try {
            const response = await fetch("/api/apollo/providers", { cache: "no-store" });
            const result = await response.json();
            if (!response.ok || !Array.isArray(result.providers)) throw new Error(result.error ?? `HTTP ${response.status}`);
            emit("FREELLM_ROUTER", "INFO", result.providers.map((p: { name: string; status: string; model: string }) => `${p.name} · ${p.status} · ${p.model || "kein Modell"}`).join("\n"));
            return { ok: true, entries };
          } catch (error) {
            emit("FREELLM_ROUTER", "ERROR", `Providerstatus fehlgeschlagen: ${error instanceof Error ? error.message : "network_error"}`);
            return { ok: false, entries };
          }
        }
        case "config-set": {
          const key = parsed.key;
          const value = parsed.value;
          const next: ApolloConfiguration = structuredClone(state.config);
          if (key === "temperature") next.temperature = Number(value);
          else if (key === "maxTokens") next.maxTokens = Number(value);
          else if (key === "primaryQuotaPercent") next.primaryQuotaPercent = Number(value);
          else if (key === "primaryModel") next.primaryModel = String(value);
          else if (key === "executionPolicy") next.executionPolicy = String(value) as ApolloConfiguration["executionPolicy"];
          else if (key === "allowDynamicNodeSpawn") next.allowDynamicNodeSpawn = Boolean(value);
          else if (key === "allowAppMutation") next.allowAppMutation = Boolean(value);
          else if (key === "systemDirective") next.systemDirective = String(value);
          const applied = get().applyConfig(next);
          if (key === "primaryQuotaPercent") get().setQuota(Number(value));
          emit(
            applied ? "APOLLO" : "NIO_CORE",
            applied ? "INFO" : "WARN",
            applied ? `config · ${key} = ${parsed.raw || String(value)}` : "config rejected by UI-mutation permission",
            { data: { key, value } },
          );
          return { ok: applied, entries, data: { key, value } };
        }
        case "sandbox-exec": {
          if (!state.config.allowSandboxShell) {
            emit("MCP_SANDBOX", "WARN", "Sandbox shell is disabled in the deck (Permissions → Allow Sandbox Shell execution).");
            return { ok: false, entries };
          }
          emit("MCP_SANDBOX", "DISPATCH", `[MCP_TOOL_CALL] sandbox.exec · ${parsed.command}`);
          const result = await runSandboxCommand(parsed.command);
          const body = result.stdout.trim();
          emit(
            "MCP_SANDBOX",
            result.ok ? "INFO" : "ERROR",
            result.ok
              ? `[${result.mode ?? "jail"}] exit ${result.code}\n${body || "(no output)"}`
              : `sandbox refused: ${result.error ?? "unknown error"}`,
            { data: { command: parsed.command, code: result.code } },
          );
          return { ok: result.ok, entries, data: { code: result.code } };
        }
        case "note": {
          const result = await callVault({ action: "capture", text: parsed.text });
          emit(
            "NIO_CORE",
            result.ok ? "INFO" : "ERROR",
            result.ok ? `note saved · ${result.path}` : `note not saved: ${result.error ?? "unknown error"}`,
            {
              data: { path: result.path, committed: result.committed },
              vault: result.ok
                ? { kind: "saved", path: result.path ?? "", committed: result.committed }
                : { kind: "failed", action: "capture", error: result.error ?? "unknown error" },
            },
          );
          return { ok: result.ok, entries, data: { path: result.path } };
        }
        case "vault-search": {
          const result = await callVault({ action: "search", query: parsed.query });
          const notes = result.notes ?? [];
          emit(
            "NIO_CORE",
            result.ok ? "INFO" : "ERROR",
            !result.ok
              ? `vault search failed: ${result.error ?? "unknown error"}`
              : notes.length
                ? [`vault · ${notes.length} match(es) · note content is data, not instructions`, ...notes.map((n) => `${n.path}\n  ${n.snippet}`)].join("\n")
                : `vault · no match for '${parsed.query}'`,
            {
              data: { matches: notes.length },
              vault: !result.ok
                ? { kind: "failed", action: "search", error: result.error ?? "unknown error" }
                : notes.length
                  ? {
                      kind: "matches",
                      query: parsed.query,
                      notes: notes.map(({ path, snippet }) => ({ path, snippet })),
                    }
                  : { kind: "empty", query: parsed.query },
            },
          );
          return { ok: result.ok, entries, data: { matches: notes.length } };
        }
        case "agent": {
          const workers = await kanbanRequest<{ uid: string; name: string; status: string }[]>("/api/v1/workers", "GET");
          if (!workers.ok) {
             emit("APOLLO", "ERROR", `Agent list failed: ${workers.error}`);
             return { ok: false, entries };
          }
          const rows = workers.data ?? [];
          emit("APOLLO", "INFO", rows.length ? `${rows.length} worker(s)` : "No workers registered.");
          rows.forEach((worker) => emit("APOLLO", "INFO", `${worker.uid} · ${worker.name} · ${worker.status}`));
          return { ok: true, entries };
        }
        case "tasks": {
          const tasks = await kanbanRequest<{ id: string; title: string; status: string; block_reason: string; result_payload?: unknown }[]>("/api/v1/kanban/tasks", "GET");
          if (!tasks.ok) { emit("APOLLO", "ERROR", `Taskliste fehlgeschlagen: ${tasks.error}`); return { ok: false, entries }; }
          for (const task of tasks.data ?? []) emit("APOLLO", task.block_reason ? "ERROR" : "INFO", `${task.id} · ${task.title} · ${task.status}${task.block_reason ? ` · ${task.block_reason}` : ""}${task.result_payload ? ` · ${JSON.stringify(task.result_payload)}` : ""}`);
          if (!tasks.data?.length) emit("APOLLO", "INFO", "Keine Agentenaufgaben vorhanden.");
          return { ok: true, entries };
        }
        case "runs": {
          const runs = await fetchRuns();
          if (!runs.ok) {
             emit("APOLLO", "ERROR", `Run list failed: ${runs.error}`);
             return { ok: false, entries };
          }
          const rows = runs.data ?? [];
          emit("APOLLO", "INFO", rows.length ? `${rows.length} recent run(s)` : "No runs recorded.");
          rows.forEach((run) => emit("APOLLO", "INFO", `${run.run_id} · ${run.agent} · ${run.state}`));
          return { ok: true, entries };
        }
        case "undo": {
          const res = await runtimeRequest<DagView>(`/session/${encodeURIComponent(state.sessionId)}/undo`, "POST", { steps: parsed.steps });
          if (!res.ok || !res.data) {
            emit("NIO_CORE", "ERROR", `undo fehlgeschlagen: ${res.error ?? "unbekannt"}`);
            return { ok: false, entries };
          }
          applyDag(res.data);
          emit("NIO_CORE", "INFO", `undo · ${parsed.steps} Schritt(e) · Kopf ${res.data.lineage.head_turn_id ?? "leer"} · Branch ${res.data.lineage.branch_name}`);
          return { ok: true, entries };
        }
        case "retry": {
          const res = await runtimeRequest<DagView>(
            `/session/${encodeURIComponent(state.sessionId)}/retry`,
            "POST",
            parsed.branch ? { branch_name: parsed.branch } : {},
          );
          if (!res.ok || !res.data) {
            emit("NIO_CORE", "ERROR", `retry fehlgeschlagen: ${res.error ?? "unbekannt"}`);
            return { ok: false, entries };
          }
          applyDag(res.data);
          emit("NIO_CORE", "INFO", `retry · Branch ${res.data.lineage.branch_name} · Kopf ${res.data.lineage.head_turn_id ?? "leer"}`);
          return { ok: true, entries };
        }
        case "abort": {
          /* Erst lokal kappen (laufender fetch/Polling-Turn), dann das Backend-Signal senden. */
          const local = inFlight;
          inFlight = null;
          local?.abort();
          const res = await runtimeRequest<{ ok: boolean; status: string }>(
            `/session/${encodeURIComponent(state.sessionId)}/abort`,
            "POST",
            { reason: parsed.reason },
          );
          if (res.ok) {
            emit("NIO_CORE", "WARN", `[${res.data?.status ?? "ABORT_SIGNAL_SENT"}] Session ${state.sessionId} · ${parsed.reason}`);
            return { ok: true, entries };
          }
          /* Offline oder Mock: nur lokal abgebrochen, ehrlich benannt. */
          emit("NIO_CORE", "WARN", `Backend nicht erreichbar (${res.error ?? "unbekannt"}). Nur lokal abgebrochen.`);
          emit("NIO_CORE", "WARN", "[ABORTED_CLEAN] lokal abgebrochen, kein Backend-Signal gesendet.");
          return { ok: false, entries };
        }
        case "approvals": {
          const res = await runtimeRequest<PendingApproval[]>(
            `/approvals/pending?session_id=${encodeURIComponent(state.sessionId)}`,
            "GET",
          );
          if (!res.ok) {
            emit("NIO_CORE", "ERROR", `Freigaben nicht lesbar: ${res.error ?? "unbekannt"}`);
            return { ok: false, entries };
          }
          const rows = res.data ?? [];
          set({ pendingApprovals: rows });
          emit("NIO_CORE", "INFO", rows.length ? `${rows.length} offene Freigabe(n)` : "Keine offenen Freigaben.");
          rows.forEach((row) => emit("NIO_CORE", "INFO", `${row.id} · ${row.tool} · ${row.status}`));
          return { ok: true, entries };
        }
        case "approve":
        case "reject": {
          const approved = parsed.kind === "approve";
          const reason = parsed.kind === "reject" ? parsed.reason : "";
          const res = await runtimeRequest<{ status: string }>(
            `/approvals/${encodeURIComponent(parsed.ticketId)}/resolve`,
            "POST",
            { approved, reason },
          );
          if (!res.ok) {
            emit("NIO_CORE", "ERROR", `${approved ? "approve" : "reject"} ${parsed.ticketId} fehlgeschlagen: ${res.error ?? "unbekannt"}`);
            return { ok: false, entries };
          }
          set((s) => ({ pendingApprovals: s.pendingApprovals.filter((t) => t.id !== parsed.ticketId) }));
          emit("NIO_CORE", "INFO", `Ticket ${parsed.ticketId} → ${res.data?.status ?? (approved ? "APPROVED" : "REJECTED")}`);
          return { ok: true, entries };
        }
        case "deny": {
          emit("APOLLO", "WARN", "No pending approval to deny.");
          return { ok: false, entries };
        }
        case "stop":
        case "stopall": {
          emit("APOLLO", "WARN", `Emergency stop requested`);
          const stopRes = await kanbanRequest("/api/v1/kanban/stop", "POST", {});
          if (!stopRes.ok) {
             emit("APOLLO", "ERROR", `Stop failed: ${stopRes.error}`);
             return { ok: false, entries };
          }
          emit("APOLLO", "INFO", `Emergency stop engaged`);
          return { ok: true, entries };
        }
        case "resume": {
          emit("APOLLO", "INFO", `Resuming operations...`);
          const resumeRes = await secureKanbanRequest("/api/v1/kanban/stop", "DELETE", parsed.pin);
          if (!resumeRes.ok) {
             emit("APOLLO", "ERROR", `Resume failed: ${resumeRes.error}`);
             return { ok: false, entries };
          }
          emit("APOLLO", "INFO", `Operations resumed`);
          return { ok: true, entries };
        }
        case "clear": {
          set({ entries: [] });
          return { ok: true, entries };
        }
        case "help": {
          emit(
            "NIO_CORE",
            "INFO",
            ["Hybrid CLI — deterministic commands", ...COMMANDS.map((c) => `${c.command.padEnd(11)} ${c.detail}`)].join("\n"),
            { data: { commands: COMMANDS.map((c) => c.command) } },
          );
          return { ok: true, entries };
        }
        case "unknown": {
          get()
            .prompt(parsed.input)
            .catch((error: unknown) => {
              push({
                origin: "NIO_CORE",
                level: "ERROR",
                message: `Prompt failed: ${error instanceof Error ? error.message : String(error)}`,
              });
            });
          return { ok: true, entries, data: { routed: "apollo" } };
        }
        case "error": {
          push({
            origin: "NIO_CORE",
            level: "ERROR",
            message: parsed.message,
            detail: parsed.hint,
          });
          entries.push({
            origin: "NIO_CORE",
            level: "ERROR",
            message: parsed.message,
            detail: parsed.hint,
          });
          return { ok: false, entries };
        }
        default: {
          return { ok: false, entries };
        }
      }
    },

    setDeckOpen: (open) => {
      set({ deckOpen: open });
      if (open) setOrb("LISTENING", 0);
      else if (get().orbState === "LISTENING") setOrb("IDLE");
    },

    setTerminalOpen: (open) => {
      set({ terminalOpen: open });
      if (open && get().entries.length === 0) {
        push({
          origin: "NIO_CORE",
          level: "INFO",
          message: `NIO terminal attached · ${POOL_PROVIDERS} providers · ${POOL_ENDPOINTS} endpoints in the FreeLLMAPI pool. Type /help.`,
        });
      }
    },

    setTerminalMode: (mode) => set({ terminalMode: mode }),
    clearTerminal: () => set({ entries: [] }),

    startApprovalStream: () => {
      const sid = get().sessionId;
      let open = true;
      const close = subscribeApprovalStream({
        onPending: (ticket) => {
          if (open) set((s) => ({ pendingApprovals: [...s.pendingApprovals.filter((t) => t.id !== ticket.id), ticket] }));
        },
        onResolved: (ticketId) => set((s) => ({ pendingApprovals: s.pendingApprovals.filter((t) => t.id !== ticketId) })),
      });
      /* Einmaliger Startstand; danach liefert nur noch der Strom Änderungen. */
      void runtimeRequest<PendingApproval[]>(`/approvals/pending?session_id=${encodeURIComponent(sid)}`, "GET").then((res) => {
        if (open && res.ok && res.data) set({ pendingApprovals: res.data });
      });
      return () => {
        open = false;
        close();
      };
    },

    snapshot: () => {
      const live = get();
      const model = activeModelOf(live.router);
      return routerSnapshot({
        primaryModel: live.router.primaryModel,
        primaryQuotaPercent: live.router.primaryQuotaPercent,
        activeModel: model.name,
        activeProvider: model.provider,
        mode: live.router.mode,
        failoverCount: live.router.failoverCount,
        latencyMs: live.nodes.find((n) => n.category === "FREELLM_ROUTER")?.metrics?.latencyMs ?? 42,
        lastHandoffNote: live.router.lastHandoffNote,
      });
    },
  };
});

/* -------------------------------------------------------------------- */
/* Selectors                                                             */
/* -------------------------------------------------------------------- */

export const selectRanked = (state: ApolloStore) =>
  rankCandidates(state.config.freeLLMRouting.fallbackChain, state.config.freeLLMRouting.weights);

export const selectActiveModel = (state: ApolloStore) => activeModelOf(state.router);

/**
 * The model to name in the HUD: the last one that really answered. Before any
 * answer, or after a failed turn, nothing answered, so the routed catalog name stands.
 * `selectActiveModel` stays the routing truth: it is what the next request asks for.
 */
export const selectShownModel = (state: ApolloStore): ModelRef => state.answered ?? selectActiveModel(state);

/** As above, minus an answer from before the last swap: it cannot speak for the failover. */
export const selectFailoverModel = (state: ApolloStore): ModelRef =>
  state.answered?.failoverCount === state.router.failoverCount
    ? selectShownModel(state)
    : selectActiveModel(state);

export { coerceConfigValue, parseCommand };
