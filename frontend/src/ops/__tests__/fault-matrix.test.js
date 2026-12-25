"use strict";
/** Fehlermatrix: Routenfreigabe im Proxy und Darstellung des echten Breaker-Zustands. */
const assert = require("node:assert/strict");
const test = require("node:test");
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");
const { isGenericValid } = require("../apollo/proxy");
const { FaultTable } = require("../faults/FaultMatrix");

const fault = {
  id: "SHELL-01", category: "shell", title: "Befehl nicht gefunden", probability: "hoch", damage: "mittel",
  early_detection: "Exit 127", signatures: ["command not found"], ladder: ["repair"], automated_action: "Reparatur-Worker",
  mitigation: "Pfad korrigieren", meta_trigger: true, breaker: "open", seen: 3, repaired: 1,
  incidents: [{ id: "f-1", task_ids: ["t-1"], reason: "<b>sh: not found</b>", status: "repairing", steps: ["repair"], repair_task_id: "t-2", note: "", created_at: "x" }],
};
const render = (props) => renderToStaticMarkup(React.createElement(FaultTable, {
  report: { faults: [fault], meta: { halted: false, open: [], threshold: 2 }, self_repair: true, repair_workers: [] },
  open: null, drills: {}, busy: null, onToggle() {}, onTest() {}, onReset() {}, ...props,
}));

test("proxy gibt nur die drei Fehler-Routen frei", () => {
  assert.equal(isGenericValid("GET", "/api/v1/faults"), true);
  assert.equal(isGenericValid("POST", "/api/v1/faults/SHELL-01/test"), true);
  assert.equal(isGenericValid("POST", "/api/v1/faults/SHELL-01/reset"), true);
  assert.equal(isGenericValid("POST", "/api/v1/faults"), false);
  assert.equal(isGenericValid("POST", "/api/v1/faults/SHELL-01/delete"), false);
  assert.equal(isGenericValid("POST", "/api/v1/faults/../audit/test"), false);
});

test("Zeile zeigt Breaker und Zaehler, Details bleiben zu", () => {
  const html = render({});
  assert.match(html, />OPEN</);
  assert.match(html, /3, 1 behoben/);
  assert.doesNotMatch(html, /Test ausführen/);
});

test("Details zeigen Vorfall, maskieren HTML und melden ein rotes Testergebnis", () => {
  const html = render({ open: "SHELL-01", drills: { "SHELL-01": { fault_id: "SHELL-01", ok: false, ran_at: "x", checks: [{ name: "Erkannt", ok: false, detail: "SYS-99" }] } } });
  assert.match(html, /Reparatur läuft/);
  assert.match(html, /&lt;b&gt;sh: not found/);
  assert.match(html, /Fehlgeschlagen: Erkannt/);
  assert.match(html, /Breaker zurücksetzen/);
});
