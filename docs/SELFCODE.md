# Self-Code-Verifikationsloop (Direktive v8.3) — E.D.I.T.H., Nexus und das Sandbox-Gate

Stand: 2026-12-01. Dieses Dokument beschreibt, was vom geschlossenen Regelkreis der
Direktive *v8.3* in diesem Repository **implementiert und getestet** ist, was belegt
ist und was weiterhin hinter dem Constitution Guard (RED, HITL) bleibt. Es ist ein
Umsetzungsnachweis, keine Produktabnahme.

## 1. Einordnung

Die Direktive hebt die Phase-1-Sperre (`allow_shell_ops=false`, `allow_test_ops=false`,
No-Self-Coding) *unter der Bedingung* auf, dass jeder Schreibvorgang durch den
Regelkreis aus Ciel, E.D.I.T.H., L.I.L.I.T.H. und Nexus verifiziert wird. Vor diesem
Stand war das im `main`-Zweig nicht der Fall (Audit `docs/audits/2026-11-08-self-modification/AUDIT.md`,
SC-05 „Kein Verifikationsschritt“): Die Policy-Gates existierten, aber weder ein
Verifikations-Skript noch ein fail-closed Merge.

Der Kreis besteht aus zwei Hälften, die jetzt im Repo sind:

| Hälfte | Modul | Herkunft | Tests |
|---|---|---|---|
| **Aufrufer**: Dispatcher prüft vor dem Merge, fail-closed | `orchestrator/kanban/dispatcher.py` (`run_sandbox_gate`, `_gate_and_merge`), `orchestrator/kanban/config.py` | Commits `8fc1e24` + `9b23257` aus `claude/project-thread-ljwlnj` (cherry-picked, `-x`) | `tests/test_kanban_dispatcher_gate.py` (12 Tests, echtes Git) |
| **Prüfer**: das Sandbox-Gate selbst | `tools/selfcode/sandbox_gate.py` | Nach dem im NIO-Notebook dokumentierten Design implementiert (Drive: `NIO Notebook/12_Status_in_Arbeit.md`, Abschnitt „Sandbox-Gate“) | `tests/test_selfcode_sandbox_gate.py` (19 Tests, inkl. Dispatcher-Integration mit dem echten Skript und einem Lauf gegen dieses Repo) |
| **Ledger**: Audit-Instanz außerhalb der Limb-Sandbox | `tools/selfcode/nexus.py` | neu | `tests/test_selfcode_sandbox_gate.py` (Ledger- und `system.log`-Einträge) |

Die Rollen der Direktive sind damit wie folgt zugeordnet (keine Parallel-Infrastruktur):

| Rolle | Wo | Aufgabe |
|---|---|---|
| **E.D.I.T.H.** (Ring-1) | `tools/selfcode/sandbox_gate.py` | Verifikation: Policy → Compile → Unittest → Smoke; ein Patch gilt nur bei `exit_code == 0` |
| **Nexus** | `tools/selfcode/nexus.py` → `runtime/ledger/execution.jsonl`, `runtime/system.log` | Append-only Ledger mit Exit-Code, Stage, Heads, Pfadlisten; `runtime/*` ist für Limbs `denied_globs` |
| **Ciel** (Ring-0) | `orchestrator/kanban/dispatcher.py`, `apollo/ciel/` | Lebenszyklus: Worktree → Worker → Gate → `merge --no-ff` (PROMOTE) oder Branch `kanban/rejected/<run_id>` (ROLLBACK, Arbeit bleibt nachvollziehbar) |
| **Noir** | `core/policy.py` (Globs) + Policy-Stufe des Gates | Blast-Radius: GREEN `workspace/*` · YELLOW `allowed_repo_globs` · RED `human_only_globs` (STOP + HITL) |
| **L.I.L.I.T.H.** | `orchestrator/refinement.py` (Vault), Kanban-Circuit-Breaker | Absturzvektor (`unittest.tail` im Gate-Report), parken statt löschen, Retry über den Breaker |

## 2. Der Vertrag (Dispatcher ↔ Gate)

```
python3 tools/selfcode/sandbox_gate.py --worktree <dir> --run-id <id> --live-repo <dir>
```

* Exit `0` = grün, `1` = rot (Code, Policy oder Vorbereitung), `2` = ungültiger Aufruf.
* Genau **eine** JSON-Zeile auf stdout; Fortschritt nur auf stderr.
* Report (Auszug): `passed`, `failed_stage` (`policy|compile|unittest|smoke|null`), `error`,
  `run_id`, `worktree_head`, `live_head`, `merge_base`, `changed_files`, `stages{…}`, `duration_s`, `budget_s`.

Der Dispatcher übersetzt den Report so (`GateDecision`):

| Gate | Dispatcher | Bedeutung |
|---|---|---|
| Exit 0 | `merged` → `git merge --no-ff kanban/<run_id>` | nur wenn Ziel-Checkout sauber und noch auf dem Ursprungszweig |
| Exit 1, `failed_stage` ∈ {compile, unittest, smoke}, `error == null` | `rejected` | Code ist rot → Circuit-Breaker → Retry; Branch bleibt als `kanban/rejected/<run_id>` |
| Exit 1, `failed_stage == policy` | `parked` | Worker hat Geschütztes geändert → Mensch |
| Exit 1 mit `error` (Vorbereitung, Budget) · Exit 2 · Absturz · Timeout · Skript fehlt | `parked` | Umgebung verhindert die Prüfung → kein Merge, kein Retry |
| Exit 0, aber Report sagt `passed: false` | `parked` | Widerspruch → fail-closed |

## 3. Stufen des Gates

Alle Stufen laufen in einer **Kopie** unter `tempfile` (Standard; `--sandbox-root`), die
nach dem Lauf gelöscht wird (GREEN-Regel: Auto-Cleanup). Weder Worktree noch Live-Repo
werden beschrieben.

1. **Policy** — `git diff --name-only <merge-base> <worktree-HEAD>`. Rot bei Treffern auf
   `tests/*`, `tools/selfcode/*` (immer), `human_only_globs` oder `denied_globs` aus der
   **Live-**`neu.config.json` (ohne Datei: Defaults identisch zu `core/config.py`).
   *Regel von Finn:* Die Tests kommen aus dem Live-Repo, nie aus dem Worktree des Workers —
   ein Worker ändert nie das, was ihn prüft (Anti-Reward-Hacking, Audit SC-03/SC-05).
2. **Vorbereitung** — `git archive HEAD` des Worktrees in die Kopie (nur Dateien und
   Verzeichnisse, keine Symlinks, keine Pfade außerhalb), dann `tests/` aus dem Live-Repo
   überblendet. Geprüft wird der **committete** Stand; Uncommittetes weist der Dispatcher
   vorher ab.
3. **Compile** — `compileall -q` über die Kopie (Syntax, ohne Import; `frontend/`, `runtime/`,
   `workspace/`, `node_modules/` usw. ausgenommen).
4. **Unittest** — `python -W error::ResourceWarning -m unittest discover -s tests -t . -q`
   in der Kopie, wie `make test-core`. `--tests a,b,c` prüft gezielt. Null gelaufene Tests
   gelten als rot (kein leeres Grün). Mit `NIO_GATE_IN_GATE=1` in der Umgebung lassen die
   Gate-Tests sich selbst aus (keine rekursive Selbstprüfung).
5. **Smoke** — `python -m orchestrator --quiet status` in der Kopie (ein Kern, der nicht
   mehr bootet, ist rot). Entfällt als `skipped`, wenn die Kopie kein `orchestrator/` hat.

Budget: `--budget-s` (Default 110 s, der Dispatcher killt bei 120 s). Erschöpft es sich in
Budget: `--budget-s` bzw. der Dispatcher-Alias `--timeout` (Default 110 s, der Dispatcher killt bei 120 s). Erschöpft es sich in
einer Stufe, meldet das Gate `failed_stage` **mit** `error` → der Dispatcher parkt statt
eines endlosen Retries.

## 4. Ledger (Nexus)

Nach der Entscheidung schreibt das Gate — best effort, das Urteil ändert sich dadurch nie —
einen Eintrag `VERIFY` in `runtime/ledger/execution.jsonl` (fortlaufend `seq`, `ts`,
`job_id`, `noir_risk_tier` `RED|YELLOW`, `verifier_kernel` `E.D.I.T.H.`,
`verification_exit_code`, `paths`, Heads) und eine Zeile `<ts> [nexus] VERIFY …` in
`runtime/system.log`. Wurzel: `<live-repo>/runtime`, übersteuerbar mit `--runtime-dir`
oder `NIO_GATE_RUNTIME_DIR`. Das sind die Felder aus Abschnitt 4 der Direktive
(Proof-of-Execution) für den Kanban-Pfad; `backup_sha256`/`post_patch_sha256` sind dort die
Commit-Heads (`worktree_head`, `live_head`) — Git ist das Backup.

## 5. Was weiterhin gesperrt ist (RED → HITL)

* **`neu.config.json`, `core/config.py`, `core/policy.py`** stehen unter dem Constitution
  Guard. Die Phase-1-Flags `allow_shell_ops` / `allow_test_ops` sind **unverändert `false`**.
  Sie sperren nur die Intent-Operationen `shell.exec` / `test.run` — und für beide gibt es
  weiterhin **keinen Handler** (`protocol/operations.json`: `implemented_by: []`). Ein
  Flip allein wäre also wirkungslos; sinnvoll ist er erst zusammen mit einem Limb, der
  `test.run` an dieses Gate delegiert. Bis dahin bleibt `docs/NEU.md` („Ausführung von Code
  ist deaktiviert“) richtig für den Intent-Pfad.
* **`tools/selfcode/*`** muss in die `human_only_globs` der Konfiguration aufgenommen werden,
  damit die Limb-Policy dieselbe Sperre kennt wie das Gate selbst. Der dafür vorbereitete
  Diff liegt als Patch bei und wird erst nach `approved_by="human"` angewendet:
  `patches/2026-12-01-selfcode-constitution-guard.patch`.
* Der Dispatcher läuft mit `NIO_KANBAN_GATE_SCRIPT` (Default `tools/selfcode/sandbox_gate.py`)
  und `NIO_KANBAN_GATE_TIMEOUT_S` (Default 120) — siehe `docs/KANBAN.md`.

## 6. Belege und Herkunft

* Audit 2026-11-08 (SC-03, SC-05, HR-07, HR-10) — Ausgangslage: kein Gate, ungeprüfter Merge.
* NIO-Notebook (Google Drive, Ordner `NIO Notebook`), Stand 2026-11-18:
  `12_Status_in_Arbeit.md` (Design des Gates, Regel von Finn, „lokal committet, nicht
  gepusht“) und `20_Offene_Aenderungen_Details.md` (vollständiger Dispatcher-Diff).
* `origin/claude/project-thread-ljwlnj` = `9b23257` (enthält `8fc1e24`): Dispatcher-Gate,
  hier per Cherry-Pick übernommen. Der Push enthielt **nicht** `tools/selfcode/sandbox_gate.py`;
  die Dispatcher-Tests prüften den Vertrag mit einem Testdouble. Das echte Skript ist mit
  diesem Stand ergänzt und der Vertrag zusätzlich gegen das echte Skript getestet
  (`TestDispatcherUsesRealGate`).
* Proof-of-Execution auf diesem Repo: `TestGateOnThisRepository` legt einen Worktree von
  `HEAD` an, committet eine Doku-Datei, läuft Policy → Compile (ganzes Repo) →
  `tests.test_policy` → Smoke und erwartet Exit 0; Ledger-Eintrag vorhanden.

## 7. Benutzung

```bash
make selfcode-gate                       # Gate-Tests + Dispatcher-Gate-Tests
python3 -m unittest tests.test_selfcode_sandbox_gate -v

# ein Worker-Worktree von Hand prüfen (Printout ist der Report)
python3 tools/selfcode/sandbox_gate.py --worktree workspace/kanban/runs/<run>/work \
    --run-id <run> --live-repo . --tests tests.test_policy

# Ledger lesen
cat runtime/ledger/execution.jsonl | python3 -c 'import json,sys; [print(json.dumps(json.loads(l), ensure_ascii=False)[:160]) for l in sys.stdin]'
```

Grenzen: Das Gate prüft in einer Kopie auf demselben Rechner, nicht in einem Container —
es schützt das Repo vor ungeprüften Ständen, nicht den Host vor bösartigem Code (das bleibt
Aufgabe der Kanban-Sandbox). Syntax- und Testfehler werden erkannt; logische Fehler mit
grünen Tests nicht.
