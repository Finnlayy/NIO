"use client";

import { ChevronDown, ChevronRight, Play, RotateCcw } from "lucide-react";
import Link from "next/link";
import { Fragment, useCallback, useEffect, useState } from "react";
import { kanbanRequest } from "../apollo/client";

export interface FaultIncident {
  id: string;
  task_ids: string[];
  reason: string;
  status: string;
  steps: string[];
  repair_task_id: string | null;
  note: string;
  created_at: string;
}

export interface FaultRow {
  id: string;
  category: "system" | "shell" | "execute";
  title: string;
  probability: string;
  damage: string;
  early_detection: string;
  signatures: string[];
  ladder: string[];
  automated_action: string;
  mitigation: string;
  meta_trigger: boolean;
  breaker: "closed" | "open" | "half_open";
  seen: number;
  repaired: number;
  incidents: FaultIncident[];
}

export interface FaultReport {
  faults: FaultRow[];
  meta: { halted: boolean; open: string[]; threshold: number };
  self_repair: boolean;
  repair_workers: string[];
}

export interface DrillResult {
  fault_id: string;
  ok: boolean;
  checks: { name: string; ok: boolean; detail: string }[];
  ran_at: string;
}

const CATEGORY: Record<FaultRow["category"], string> = { system: "System", shell: "Shell", execute: "Ausführung" };
const LEVEL: Record<string, string> = {
  niedrig: "border-emerald-400/30 text-emerald-300",
  mittel: "border-amber-400/30 text-amber-300",
  hoch: "border-orange-400/40 text-orange-300",
  "sehr hoch": "border-rose-400/40 text-rose-300",
};
const BREAKER: Record<FaultRow["breaker"], { label: string; className: string }> = {
  closed: { label: "CLOSED", className: "border-emerald-400/30 bg-emerald-400/10 text-emerald-300" },
  half_open: { label: "HALF-OPEN", className: "border-amber-400/40 bg-amber-400/10 text-amber-200" },
  open: { label: "OPEN", className: "border-rose-400/40 bg-rose-400/10 text-rose-200" },
};
const STATUS: Record<string, string> = {
  open: "wartet",
  repairing: "Reparatur läuft",
  restart: "Neustart nötig",
  probing: "Probelauf",
  escalated: "wartet auf Finn",
  closed: "geschlossen",
};
const STEP: Record<string, string> = { retry: "neuer Versuch", repair: "Reparatur-Worker" };

function Pill({ className, children }: { className: string; children: string }) {
  return <span className={`inline-block whitespace-nowrap rounded-md border px-2 py-0.5 text-xs ${className}`}>{children}</span>;
}

function Card({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <section className="min-w-0 rounded-lg border border-white/10 bg-black/20 p-4">
      <h3 className="mb-2 text-sm font-semibold text-slate-100">{title}</h3>
      <div className="space-y-2 text-sm text-slate-300">{children}</div>
    </section>
  );
}

export function FaultDetails({ fault, drill, busy, onTest, onReset }: {
  fault: FaultRow;
  drill?: DrillResult;
  busy: boolean;
  onTest: () => void;
  onReset: () => void;
}) {
  return (
    <div className="grid gap-3 lg:grid-cols-3">
      <Card title="Signatur und Ablauf">
        <ul className="space-y-1 font-mono text-xs text-slate-400">
          {fault.signatures.length === 0 && <li>Greift, wenn kein anderes Muster passt.</li>}
          {fault.signatures.map((s) => <li key={s} className="break-all">{s}</li>)}
        </ul>
        <p>{fault.automated_action}</p>
        <p className="text-slate-400">Reihenfolge: {[...fault.ladder.map((s) => STEP[s] ?? s), "Finn"].join(", dann ")}</p>
      </Card>
      <Card title="Test des Abschaltpfads">
        <p>Spielt den Fehler in einer Wegwerf-Datenbank durch. Der laufende Betrieb bleibt unberührt.</p>
        <button type="button" disabled={busy} onClick={onTest}
          className="inline-flex items-center gap-2 rounded-lg border border-cyan-400/30 bg-cyan-400/10 px-3 py-1.5 text-cyan-100 disabled:opacity-50">
          <Play size={14} /> {busy ? "Läuft …" : "Test ausführen"}
        </button>
        {drill && (
          <ul aria-live="polite" className="space-y-1">
            {drill.checks.map((c) => (
              <li key={c.name} className={c.ok ? "text-emerald-300" : "text-rose-300"}>
                {c.ok ? "Bestanden" : "Fehlgeschlagen"}: {c.name} <span className="text-slate-400">({c.detail})</span>
              </li>
            ))}
          </ul>
        )}
      </Card>
      <Card title="Vorfälle">
        {fault.incidents.length === 0 && <p className="text-slate-400">Bisher keine blockierte Aufgabe.</p>}
        {fault.incidents.map((i) => (
          <div key={i.id} className="border-b border-white/5 pb-2 last:border-0">
            <p className="text-slate-100">{STATUS[i.status] ?? i.status}{i.note && `: ${i.note}`}</p>
            <p className="break-words font-mono text-xs text-slate-400">{i.reason.slice(0, 200)}</p>
            <p className="font-mono text-xs text-slate-500">{i.task_ids.join(", ")}</p>
          </div>
        ))}
        {fault.breaker !== "closed" && (
          <button type="button" disabled={busy} onClick={onReset}
            className="inline-flex items-center gap-2 rounded-lg border border-white/15 px-3 py-1.5 text-slate-200 disabled:opacity-50">
            <RotateCcw size={14} /> Breaker zurücksetzen
          </button>
        )}
      </Card>
    </div>
  );
}

export function FaultTable({ report, open, drills, busy, onToggle, onTest, onReset }: {
  report: FaultReport;
  open: string | null;
  drills: Record<string, DrillResult>;
  busy: string | null;
  onToggle: (id: string) => void;
  onTest: (id: string) => void;
  onReset: (id: string) => void;
}) {
  const order = ["system", "shell", "execute"];
  const rows = [...report.faults].sort((a, b) => order.indexOf(a.category) - order.indexOf(b.category) || a.id.localeCompare(b.id));
  return (
    <div className="overflow-x-auto rounded-xl border border-white/10">
      <table className="w-full min-w-[1080px] text-left text-sm">
        <thead className="bg-white/5 text-xs text-slate-400">
          <tr>
            {["Nr.", "Fehler", "Wahrscheinlichkeit", "Schaden", "Früherkennung", "Gegenmaßnahme", "Gesehen", "Breaker", "Details"].map((h) => (
              <th key={h} scope="col" className="px-3 py-3 font-medium">{h}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((f) => (
            <Fragment key={f.id}>
              <tr className="border-t border-white/5 align-top">
                <td className="whitespace-nowrap px-3 py-3 font-mono text-xs text-slate-400">{f.id}</td>
                <td className="px-3 py-3">
                  <p className="font-medium text-slate-100">{f.title}</p>
                  <p className="text-xs text-slate-400">{CATEGORY[f.category]}{f.meta_trigger && ", zählt für den Meta-Breaker"}</p>
                </td>
                <td className="px-3 py-3"><Pill className={LEVEL[f.probability] ?? ""}>{f.probability}</Pill></td>
                <td className="px-3 py-3"><Pill className={LEVEL[f.damage] ?? ""}>{f.damage}</Pill></td>
                <td className="px-3 py-3 text-slate-300">{f.early_detection}</td>
                <td className="px-3 py-3 text-slate-300">{f.mitigation}</td>
                <td className="whitespace-nowrap px-3 py-3 tabular-nums text-slate-300">{f.seen}{f.repaired > 0 && `, ${f.repaired} behoben`}</td>
                <td className="px-3 py-3"><Pill className={BREAKER[f.breaker].className}>{BREAKER[f.breaker].label}</Pill></td>
                <td className="px-3 py-3">
                  <button type="button" aria-expanded={open === f.id} aria-label={`Details zu ${f.id}`} onClick={() => onToggle(f.id)}
                    className="rounded-lg border border-white/10 p-1.5 text-slate-300 hover:text-cyan-200">
                    {open === f.id ? <ChevronDown size={16} /> : <ChevronRight size={16} />}
                  </button>
                </td>
              </tr>
              {open === f.id && (
                <tr className="bg-white/[0.02]">
                  <td colSpan={9} className="p-3">
                    <FaultDetails fault={f} drill={drills[f.id]} busy={busy === f.id} onTest={() => onTest(f.id)} onReset={() => onReset(f.id)} />
                  </td>
                </tr>
              )}
            </Fragment>
          ))}
        </tbody>
      </table>
    </div>
  );
}

async function call<T>(path: string, method: "GET" | "POST"): Promise<T> {
  const result = await kanbanRequest<T>(path, method);
  if (!result.ok || !result.data) throw new Error(result.error ?? "leere Antwort der Kanban-API");
  return result.data;
}

export function FaultMatrix() {
  const [report, setReport] = useState<FaultReport | null>(null);
  const [error, setError] = useState("");
  const [open, setOpen] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [drills, setDrills] = useState<Record<string, DrillResult>>({});

  const load = useCallback(async () => {
    try {
      setReport(await call<FaultReport>("/api/v1/faults", "GET"));
      setError("");
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }, []);

  useEffect(() => {
    const first = setTimeout(load, 0);
    const timer = setInterval(load, 10_000);
    return () => {
      clearTimeout(first);
      clearInterval(timer);
    };
  }, [load]);

  const act = async (id: string, work: () => Promise<void>) => {
    setBusy(id);
    try {
      await work();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(null);
    }
  };

  return (
    <main className="mx-auto max-w-[1500px] space-y-4 p-4 sm:p-6">
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="text-2xl font-semibold text-slate-100">Fehlermatrix</h1>
          <p className="max-w-2xl text-sm text-slate-400">
            Was schiefgehen kann, woran NIO es erkennt und was dann passiert. Wahrscheinlichkeit und Schaden sind Schätzungen, „Gesehen“ ist gezählt.
          </p>
        </div>
        <Link href="/apollo" className="rounded-lg border border-white/10 px-3 py-1.5 text-sm text-slate-300 hover:text-cyan-200">Zu Apollo</Link>
      </header>
      {error && <p role="alert" className="rounded-lg border border-rose-400/30 bg-rose-400/10 p-3 text-sm text-rose-200">Keine aktuellen Daten: {error}</p>}
      {report && (
        <>
          <p role="status" className={`rounded-lg border p-3 text-sm ${report.meta.halted ? "border-rose-400/40 bg-rose-400/10 text-rose-100" : "border-white/10 text-slate-300"}`}>
            {report.meta.halted
              ? `Meta-Breaker offen (${report.meta.open.join(", ")}). Die Selbstreparatur steht, bis ein Fehler behoben oder zurückgesetzt ist.`
              : `Meta-Breaker zu. Er hält die Selbstreparatur an, sobald ${report.meta.threshold} verschiedene Fehler offen sind.`}{" "}
            {!report.self_repair && "Selbstreparatur ist abgeschaltet. "}
            {report.repair_workers.length ? `Reparatur-Worker: ${report.repair_workers.join(", ")}.` : "Es ist kein Reparatur-Worker angelegt, Reparaturen gehen deshalb an dich."}
          </p>
          <FaultTable
            report={report} open={open} drills={drills} busy={busy}
            onToggle={(id) => setOpen(open === id ? null : id)}
            onTest={(id) => act(id, async () => {
              const result = await call<DrillResult>(`/api/v1/faults/${id}/test`, "POST");
              setDrills((d) => ({ ...d, [id]: result }));
            })}
            onReset={(id) => act(id, async () => {
              await call(`/api/v1/faults/${id}/reset`, "POST");
              await load();
            })}
          />
        </>
      )}
      {!report && !error && <p className="text-sm text-slate-400">Lade Fehlermatrix …</p>}
    </main>
  );
}
