# Hermes-Kanban

Hermes-Kanban ist ein verteiltes Task-Management-System, das auf Agenten und einem auditierbaren Ledger basiert.
Das System ist in drei Ebenen unterteilt:

## Architektur

```text
+-------------------------------------------------+
| Layer 1: Apollo / Telegram / Obsidian Vault     |
| (Interfaces & Persistence für Menschen)         |
+-------------------------------------------------+
                         |
+-------------------------------------------------+
| Layer 2: Dispatcher / Reaper / Bus / Store      |
| (Kern-Logik, Zustand, Zuweisung, Events)        |
+-------------------------------------------------+
                         |
+-------------------------------------------------+
| Layer 3: Docker-Sandbox / Rust-Limbs            |
| (Sichere, isolierte Ausführung)                 |
+-------------------------------------------------+
```

## Zustandsmaschine (TaskStatus)

Der Zustand eines Tasks folgt einer strengen Maschine.

| Aktuell | Erlaubte Folgezustände |
|---|---|
| `triage` | `backlog`, `blocked` |
| `backlog` | `ready`, `blocked`, `completed` |
| `ready` | `in_progress`, `backlog`, `blocked` |
| `in_progress` | `completed`, `blocked`, `ready` |
| `blocked` | `triage`, `backlog`, `ready` |
| `completed` | (keine) |

*(Quelle: `ALLOWED_TRANSITIONS` in `orchestrator/kanban/models.py`)*

## Konfiguration (Umgebungsvariablen)

Das System wird ausschließlich über `NIO_KANBAN_*` Umgebungsvariablen konfiguriert (additiv und ohne externe Abhängigkeiten lauffähig).

| Variable | Bedeutung | Default |
|---|---|---|
| `NIO_KANBAN_STORE` | Backend-Typ (sqlite / postgres) | `sqlite` |
| `NIO_KANBAN_SQLITE_PATH` | Pfad zur SQLite DB | `runtime/kanban/kanban.db` |
| `NIO_KANBAN_PG_DSN` | DSN für Postgres | `""` |
| `NIO_KANBAN_BUS` | Event-Bus (memory / redis) | `memory` |
| `NIO_KANBAN_REDIS_URL` | Redis URL | `redis://127.0.0.1:6379/0` |
| `NIO_KANBAN_SANDBOX` | Sandbox-Typ (subprocess / docker) | `docker` |
| `NIO_KANBAN_IMAGE` | Docker Image für JIT-Worker | `python:3.12-slim` |
| `NIO_KANBAN_CPUS` | CPU-Limit für Sandbox | `1.0` |
| `NIO_KANBAN_MEMORY` | Speicher-Limit für Sandbox | `512m` |
| `NIO_KANBAN_PIDS` | PIDs-Limit für Sandbox | `256` |
| `NIO_KANBAN_NETWORK` | Netzwerkmodus für Sandbox | `none` |
| `NIO_KANBAN_DOCKER_BIN` | Pfad zur Docker Binary | `docker` |
| `NIO_KANBAN_TICK_S` | Scheduler Tick | `2.0` |
| `NIO_KANBAN_HEARTBEAT_S` | Worker Heartbeat Intervall | `5.0` |
| `NIO_KANBAN_HEARTBEAT_TTL_S`| Worker Heartbeat TTL | `20.0` |
| `NIO_KANBAN_REAPER_GRACE_S` | Zeit bis Reaper aufräumt | `30.0` |
| `NIO_KANBAN_TASK_DEADLINE_S`| Ausdrückliche Frist je Task. Ohne Vorgabe (oder `0`) wird die Zeit gemessen, nicht begrenzt | keine |
| `NIO_KANBAN_SAFETY_NET_S` | Zombie-Schutz ohne Frist: Task wird blockiert statt neu gestartet, der Zwischenstand bleibt als `kanban/rejected/<run_id>`. `0` = aus | `3600.0` |
| `NIO_KANBAN_STOP_GRACE_S` | Grace-Period für Worker Stop | `10.0` |
| `NIO_KANBAN_MAX_CONCURRENT` | Max parallele Worker | `1` |
| `NIO_KANBAN_BREAKER_THRESHOLD`| Failures vor Circuit Break | `3` |
| `NIO_KANBAN_BREAKER_COOLDOWN_S`| Cooldown nach Break | `600.0` |
| `NIO_KANBAN_SELF_REPAIR`| Selbstreparatur; `0` = Fehler nur erkennen und anzeigen, laufende Reparaturen pausieren | `1` |
| `NIO_KANBAN_META_BREAKER`| Zahl verschiedener offener Fehler, ab der die Selbstreparatur anhält | `2` |
| `NIO_KANBAN_GATE_SCRIPT` | Sandbox-Gate vor dem Merge eines Worker-Branches (`--live-repo` = `workspace_repo`). Code rot: Retry; Umgebung/Policy/Skript fehlt: Task blockiert. Nicht gemergte Arbeit bleibt als `kanban/rejected/<run_id>` | `tools/selfcode/sandbox_gate.py` |
| `NIO_KANBAN_GATE_TIMEOUT_S` | Hartes Timeout des Gates (Ablauf: kein Merge); das Gate selbst bekommt 10 s weniger | `900.0` |
| `NIO_KANBAN_WORKSPACE` | Workspace Verzeichnis | `workspace/kanban` |
| `NIO_OBSIDIAN_VAULT` | Obsidian Vault Verzeichnis | `workspace/obsidian` |
| `NIO_KANBAN_SECRET_ALLOWLIST`| Erlaubte Secrets | `""` |
| `NIO_KANBAN_API_TOKEN` | Bearer Token für API | `""` |
| `NIO_KANBAN_APOLLO_TOKEN` | Eingeschränktes Token für Apollo (nur UI-Routen) | `""` |
| `NIO_KANBAN_API_HOST` | Host für FastAPI | `127.0.0.1` |
| `NIO_KANBAN_API_PORT` | Port für FastAPI | `8740` |
| `NIO_KANBAN_SANDBOX_API_URL`| API URL (von innen erreichbar) | `http://host.docker.internal:8740` |
| `TELEGRAM_BOT_TOKEN` | Token für Telegram-Bot | `""` |
| `TELEGRAM_CHAT_ID` | Chat-ID für Alerts | `""` |

*(Defaults stammen aus `orchestrator/kanban/config.py`)*

## Backends wählen

- **Datenbank:** `NIO_KANBAN_STORE=sqlite` oder `postgres`. Bei `postgres` wird `NIO_KANBAN_PG_DSN` benötigt. (Erfordert das Extra `kanban` mit `asyncpg`).
- **Bus:** `NIO_KANBAN_BUS=memory` für lokale Single-Process Tests, `redis` für verteiltes Setup.
- **Sandbox:** `NIO_KANBAN_SANDBOX=docker` (Default) für vollständige Isolation oder `subprocess` für lokale Ausführung. `subprocess` führt nur `runtime: noop` aus, jede andere Runtime wird abgelehnt.
  Die Docker-Sandbox setzt `no-new-privileges`. Das Docker-Snap unter Ubuntu verweigert damit jeden Containerstart (`exec ...: operation not permitted`, Exit 255), weil AppArmor den Profilwechsel blockiert. Dafür ein Docker ohne Snap verwenden, zum Beispiel das apt-Paket `docker.io`.

## Sicherheitsmodell

- **Task-Token-Scopes:** Jede Sandbox erhält ein dediziertes, kurzlebiges Token, das nur für spezifische Tool-Aufrufe (über `/api/v1/kanban/tools/{name}`) gültig ist.
- **Secret-Injektion:** Secrets werden nicht in Shell-Argumenten (`argv`) übergeben.
- **Container-Härtung:** Docker-Sandboxes haben strenge CPU-, Memory- und PID-Limits und verwenden standardmäßig kein Netzwerk (`network=none`), außer es wird explizit autorisiert.
- **Audit-Ledger:** Jede wichtige Aktion wird append-only im Hash-Ketten-Ledger dokumentiert. Die Datenbank schützt die Tabelle durch Append-Only-Trigger.
- **Prinzip:** "Kein Push/PR durch Worker" - Der Agent meldet den Erfolg oder Patch zurück, commited aber nicht selbst in den Haupt-Branch.

## SOUL.md und Vault

Die "Seele" eines Workers (System Prompt und Anweisungen) liegt in `SOUL.md`. Jede Ausführung eines Tasks erzeugt "Experiences" (Erfahrungsberichte), die als Markdown-Dateien im Obsidian Vault synchronisiert werden:
`workspace/obsidian/workers/{worker_uid}/experiences/{datum}-{task_id}.md` (plus `SOUL.md` und `history.md` je Worker sowie eine Notiz je Task, verlinkt per `[[task-{id}]]`). Schlaegt der Vault-Schreibvorgang fehl, bleibt die Experience als `vault_sync_pending` markiert und der Reaper holt die Synchronisation nach.

## API-Routen

Präfix: `/api/v1`
Authentifizierung: Operator-Routen verlangen `Authorization: Bearer <NIO_KANBAN_API_TOKEN>` (falsches Token: `401`). Ist auf dem Server kein `NIO_KANBAN_API_TOKEN` gesetzt, antworten sie mit `503`. `NIO_KANBAN_APOLLO_TOKEN` gilt nur für `GET/POST /kanban/boards`, `GET/POST /kanban/tasks`, `GET/POST /workers`, `POST/DELETE /kanban/stop` und `POST /approvals/issue`; alle anderen Operator-Routen antworten darauf mit `401`. `POST /kanban/tools/{name}` akzeptiert ausschliesslich das kurzlebige Task-Token des Workers (`403`, wenn der Task nicht zum Token gehoert).

- `GET /kanban/boards`
- `POST /kanban/boards`
- `GET /kanban/tasks`
- `POST /kanban/tasks`
- `GET /kanban/tasks/{task_id}`
- `POST /kanban/tasks/{task_id}/transition`
- `GET /kanban/tools`
- `POST /kanban/tools/{name}` (nimmt Task-Token)
- `GET /workers`
- `POST /workers`
- `GET /workers/{uid}`
- `POST /workers/{uid}/spawn`
- `GET /workers/{uid}/experiences`
- `GET /audit`
- `GET /audit/verify`
- `GET /rust-limbs`
- `POST /rust-limbs`
- `POST /rust-limbs/{name}/invoke`

## Fehlermatrix und Selbstreparatur

`faults.py` liest das Audit-Ledger und ordnet jeden Fehlschlag einem Eintrag aus `fault_catalog.json` zu (System, Shell,
Ausführung). Blockiert ein Fehler einen Task, öffnet sein Breaker und die Leiter des Eintrags läuft ab:

1. `retry`: ein Probelauf, der Fehlertext steht dabei in der Aufgabe.
2. `repair`: Task für den Reparatur-Worker. Seine Änderung geht durch das normale Sandbox-Gate.
3. Danach Finn, per Notifier-Alarm.

- **Behoben** heißt: Reparatur ist gemergt **und** der ursprüngliche Task lief danach durch. Kommt derselbe Fehler zurück, folgt die
  nächste Stufe, nicht dieselbe noch einmal.
- **Keine Schleifen:** Reparatur-Tasks lösen keine Reparaturen aus, je Task gibt es höchstens vier automatische Schritte.
- **Meta-Breaker:** Sind zwei verschiedene Fehler offen, startet NIO keine Reparatur und keinen Probelauf mehr. Andere Tasks laufen weiter.
- **Meldung:** Jede übernommene Reparatur meldet NIO mit Merge-Commit, denn „läuft wieder“ heißt nicht „fachlich richtig“. Scheitert die
  Aufgabe nach einer Reparatur an einem anderen Fehler, geht der Fall an Finn, statt eine zweite Reparatur daraufzusetzen.
- **Neue Dateien:** Legt eine Reparatur Dateien an, gibt es keinen Probelauf, sondern einen Alarm. Im Test erfand ein Modell so Messdaten und ein
  Programm. Der Merge ist dann schon im Ziel-Repo, die Meldung nennt den Befehl zum Zurücknehmen. Erfundene Werte im Code erkennt das nicht.
- **Nie automatisch:** fehlende Programme, Zugangsdaten, voller Datenträger, fehlende Laufzeit, gestörtes Gate, geschützte Pfade, Zeitgrenzen, Unbekanntes.
- **Fehler im Dispatcher selbst** werden im NIO-Repo repariert; der Fix wirkt erst nach einem Neustart, danach folgt der Probelauf.
- **Erststart:** Gezählt wird ab dem ersten Start, alte blockierte Tasks bleiben unberührt.
- `probability` und `damage` im Katalog sind Schätzungen, `seen` und `repaired` sind gezählt.

Reparatur-Worker einmalig anlegen (braucht den OpenCode-Aufbau aus `docs/kanban/OPENCODE.md`):

```bash
python3 -m orchestrator kanban worker create reparatur --name Reparatur --skill reparatur --soul-file deploy/workers/reparatur.soul.md
```

Ohne ihn gehen Reparaturfälle als Alarm an Finn. Er übernimmt ausschließlich Tasks mit dem Skill `reparatur`.
Oberfläche: `/faults` in Apollo. API: `GET /api/v1/faults`, `POST /api/v1/faults/{id}/test`, `POST /api/v1/faults/{id}/reset`.

## CLI-Befehle

Der Einstieg ist `python3 -m orchestrator [--json] kanban`:
- `kanban init`: Store anlegen / Schema migrieren.
- `kanban board create <name>`: Neues Board erstellen.
- `kanban board list`: Boards auflisten.
- `kanban task create --board <id> --title <title> [--description <desc> | --description-file <file>] [--parent <id>] [--dep <id>] [--skill <skill>] [--priority <prio>] [--status <status>] [--repo <repo>]`: Task erstellen.
- `kanban task list [--board <id>] [--status <status>]`: Tasks auflisten.
- `kanban task show <id>`: Details eines Tasks anzeigen.
- `kanban task transition <id> <status> [--reason <reason>]`: Zustand ändern.
- `kanban worker create <uid> [--name <name>] [--skill <skill>] [--soul-file <file>]`: Worker anlegen.
- `kanban worker list`: Worker auflisten.
- `kanban tick [--wait]`: Führt Dispatcher und Reaper manuell aus (mit `--wait` wartet er auf gestartete Worker).
- `kanban serve [--host <host>] [--port <port>] [--no-api]`: Startet die Dauerüberwachung, standardmäßig inkl. API.
- `kanban fault list`: Zeigt die Fehlermatrix mit Breaker-Zustand und Zählern.
- `kanban fault test [<ID>]`: Übt den Abschaltpfad in einer Wegwerf-Datenbank (ohne ID: alle). Exit 1, wenn einer nicht greift.
- `kanban fault reset <ID>`: Schließt den Breaker von Hand. Blockierte Tasks bleiben blockiert.
- `kanban audit verify`: Prüft die Integrität der Hash-Kette.
- `kanban audit tail [-n <int>]`: Gibt die letzten N Audit-Einträge aus.

## Betriebsrezepte

- **Crash-Recovery:** Ein `in_progress`-Task ohne Heartbeat (TTL `NIO_KANBAN_HEARTBEAT_TTL_S`) wird nach `NIO_KANBAN_REAPER_GRACE_S` vom `Reaper` als Fehlschlag gewertet: unter der Schwelle zurück nach `ready` (`attempts + 1`), bei Erreichen der Schwelle `blocked`.
- **Breaker zurücksetzen:** Nach `NIO_KANBAN_BREAKER_THRESHOLD` Fehlschlägen steht der Task auf `blocked` (Audit-Eintrag + Telegram-Alert), der Worker-Breaker bleibt `NIO_KANBAN_BREAKER_COOLDOWN_S` offen. Task nach Ursachenbehebung freigeben: `python3 -m orchestrator kanban task transition <ID> ready --reason "..."`. Der Worker nimmt erst nach Ablauf des Cooldowns wieder Arbeit an.
- **Audit:** Regelmäßig mit `python3 -m orchestrator kanban audit verify` die Hash-Kette prüfen, um unbemerkte Manipulationen auszuschließen.
