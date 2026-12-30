# NIO: Wahrheitsbericht

- **Stand:** `main` @ `c3d4102`, geprüft am 2026-12-25
- **Grundlage:** frischer Graphify-Lauf (0.9.133, nur Code-Extraktion, kein Modell), danach jede Aussage am Quelltext geprüft
- **Graph:** 795 Dateien, 12.273 Knoten, 30.485 Kanten (87 % direkt gelesen, 13 % abgeleitet)
- **Nicht geprüft:** Finns Rechner. Laufende Dienste, `nio.env`, angelegte Worker und lokale Änderungen sind hier unbekannt.

## Einstufung

| Stufe | Bedeutung |
|---|---|
| **Belegt** | Im Code verdrahtet und hier durch Lauf oder Test bestätigt |
| **Verdrahtet** | Produktiver Aufrufer im Code gefunden, der ganze Weg hier nicht ausgeführt |
| **Baustein** | Code existiert, aber ohne produktiven Aufrufer |
| **Fehlt** | Kein Code gefunden |

## Kurzfassung

NIO ist als Betriebssystem für Agenten angelegt: ein Operator, lokal, fail-closed (`docs/ROADMAP-OS.md`).
Einen Auftrag in einem Git-Worktree bearbeiten, prüfen und mergen ist im Code durchgehend verdrahtet.
**Der volle Kreislauf „Lücke erkennen, Werkzeug bauen, testen, einbinden, weiterarbeiten" ist nicht geschlossen.**
Es fehlen fünf Verbindungen, siehe unten.

## Was NIO kann

| Fähigkeit | Stufe | Beleg |
|---|---|---|
| Intent → Limb → Result mit Uhr, Rechten, Subprozess | Belegt | `orchestrator/runner.py` `dispatch`/`_spawn`; `scripts/ci_e2e_unlimited.py` Exit 0 |
| Kanban: Aufgabe annehmen, zuweisen, ausführen, protokollieren | Belegt | `orchestrator/kanban/dispatcher.py` `tick`; `scripts/ci_e2e_kanban.py` Exit 0 |
| Testgate vor dem Merge, Tests kommen aus dem Live-Repo | Belegt | `tools/selfcode/sandbox_gate.py`; Probe-Branch mit Doku-Änderung grün in 72 s |
| Automatischer Merge bei grünem Gate, sonst Ablage unter `kanban/rejected/` | Belegt (Tests) | `dispatcher.py` `_gate_and_merge`; `tests/test_kanban_dispatcher_gate.py` |
| Code schreiben mit OpenCode im Container | Verdrahtet | `worker_entry.py` `_run_opencode`. Echter Modelllauf laut `docs/kanban/OPENCODE.md` nicht verifiziert |
| Nächster Durchgang nach Fehlschlag im NEU-Kern | Verdrahtet | `orchestrator/planner.py`, aufgerufen in `runner.py`. Im Dev-Profil nur 1 Durchgang |
| Chat aus Apollo als Kanban-Aufgabe | Verdrahtet | `frontend/src/apollo/client.ts`. Der Chat-Worker hat keinen Zugriff auf Code (`deploy/workers/apollo.soul.md`) |
| Notizen suchen und ablegen | Verdrahtet | Limb `vault` |

Limbs: 7 aktiv (`echo`, `bootstrap`, `vault`, `rea`, `trading`, `speech`, `toolbox`), 1 geplant (`openmanus`).

## Die fünf offenen Verbindungen

1. **Freitext wird nicht zerlegt.** `build_runtime` setzt fest `ChecklistDecomposer` ein. Er versteht nur `- [ ]` und
   nummerierte Listen. `LLMDecomposer` hat keinen produktiven Aufrufer.
2. **Eine fehlende Fähigkeit wird nicht erkannt.** Passt kein Worker zu `required_skills`, bleibt die Aufgabe still auf
   `ready` (`dispatcher.py`, `if not candidates: continue`). Nachgestellt mit Skill `modbus`: nach drei Ticks weiter
   `ready`, keine Meldung, kein Bauauftrag.
3. **Ein neuer Limb kommt nicht automatisch durch.** `limbs/registry.json`, `protocol/operations.json` und `tests/*` sind
   geschützt. Das Gate stoppt solche Branches in der Stufe `policy`. Nachgestellt: Exit 1. Das ist Absicht und braucht
   heute einen Menschen.
4. **Aufträge aus Apollo haben kein Repo.** `createApolloTask` setzt kein `workspace_repo`. Damit gibt es keinen
   Worktree, kein Gate und keinen Merge. Über die CLI geht es mit `kanban task create --repo`.
5. **Erfahrung fließt nicht zurück.** Der Dispatcher legt `history.md` in den Lauf, aber `worker_entry.py` liest die
   Datei nicht. Der Grund eines Fehlschlags steht im Audit-Ledger, nicht im Auftrag des nächsten Versuchs.

## Weitere Befunde

- **Ciel ist überwiegend ein Baustein.** `build_ciel_layer` hat keinen Aufrufer außerhalb von Doku und Tests.
  Kanban nutzt aus Ciel das DAG-Gedächtnis, die Freigabe-Policy und die Tool-Registry. Die Policy wird nur gebaut,
  nicht global eingeschaltet.
- **Der Refinement-Daemon testet, heilt über die CLI aber nichts.** `cli.py` übergibt keinen Healer, also greift
  `NullHealer`.
- **`memory_bridge.py`** hat außerhalb der Tests keinen Importeur.
- **`BudgetTracker`** wird nur in `limbs/agent_base.py` genutzt, nicht für alle Modellaufrufe.
- **Der Standard-Worker `noop`** meldet `completed`, ohne zu arbeiten. `completed` allein ist deshalb kein Beweis.
- **Modellweg von OpenCode unklar.** `config/opencode/opencode.json` nennt Groq in der Cloud als Standard, die Sandbox
  verlangt ein internes Netz. Ob das bei Finn erreichbar ist, wurde nicht geprüft.
- **Apps hosten** steht in der Roadmap unter „Später" (M7). Dass NIO eine App von Anfang bis Ende gebaut hat, ist im
  Repo nicht dokumentiert. Das kann auf Finns Rechner anders sein.
- **OT-Anbindungen fehlen.** Keine Treffer für SNMP, Modbus, OPC UA, Syslog, CSAF, SAP.

## Zustand der Tore

| Prüfung | Ergebnis |
|---|---|
| Kern-Tests, Compile, Smoke (im Gate) | grün |
| Architect-Suite | 237 Tests, OK, 5 übersprungen |
| `ruff check .` | **71 Fehler**, auch in der CI |
| CI „NEU" auf `main` | **rot** seit 2026-11-23, zuletzt grün am 2026-11-17 (`2383f04`) |

Ursache der CI-Testfehler: `test_routing_guard_for_repo_tasks` committet ohne Git-Identität (alle drei
Python-Versionen). Unter Python 3.12 scheitern zusätzlich drei Docker-Sandbox-Tests, deren Ursache hier nicht
untersucht wurde. `mypy` war hier wegen fehlender Pakete nicht aussagekräftig.

## Veraltete Aussagen in der Doku

- `docs/audits/2026-11-08-self-modification/`: SC-05 und HR-10 beschreiben den Stand vor dem Gate und dem Auto-Merge.
- `docs/ARCHITECTURE.md` und `CLAUDE.md`: `neu.yml` sei noch nicht aktiviert. Die Datei liegt in `.github/workflows/`.
- `docs/TESTING.md`: 360 Tests. Die CI führt 941 aus.

## Graph selbst erzeugen

```bash
uv tool install graphifyy
graphify update .                 # nur Code, ohne Modell
graphify callers <Symbol>         # wer ruft das auf?
graphify importers <Datei>
```

Der eingecheckte Stand in `graphify-out/` ist vom 2026-11-11 und kennt Gate und Auto-Merge nicht.
Aufrufe über Strings, Konfiguration oder HTTP sieht der Graph nicht. „Kein Aufrufer" deshalb immer mit `rg` gegenprüfen.
