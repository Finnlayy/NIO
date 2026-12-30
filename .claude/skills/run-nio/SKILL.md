---
name: run-nio
description: Build, start, run, test and drive NIO (Neural Orchestrator) - the Python orchestrator CLI, the TS API server on port 4000 and the Apollo UI on port 4001. Use when asked to run NIO, start the UI or API, dispatch an intent to a limb, search the vault, take a screenshot of Apollo or the ops grid, click through the UI, or run the NIO tests.
---

# run-nio

NIO hat drei Oberflaechen. Die Apollo-UI (Next, Port 4001) steuert ein Agent ueber
`.claude/skills/run-nio/driver.mjs`: einen abhaengigkeitsfreien Chrome-DevTools-Treiber, der
Befehle von stdin liest. Den Orchestrator steuert man ueber `python3 -m orchestrator`, die
TS-Middleware (Port 4000) ueber `curl`. Alle Pfade gelten relativ zum Repo-Root `NIO/`.
Aufgaben an die API routen (nicht starten oder testen): Skill `.agents/skills/neural-intelligence-network`.

## Prerequisites

Geprueft mit Python 3.14.4, Node v24.22.3 und `/usr/bin/google-chrome`. Der Treiber braucht
Node 22+ (eingebautes `WebSocket`) und ein Chrome oder Chromium. Playwright, `chromium-cli` und
`xvfb` sind nicht noetig.

```bash
python3 --version; node --version; ls /usr/bin/google-chrome
```

## Build

```bash
npm run build                      # TS-Middleware -> dist/ (fuer Port 4000)
```

Der Python-Kern braucht keinen Build (nur stdlib). `frontend/node_modules` muss vorhanden sein.

## Run (agent path)

### 1. Apollo-UI starten oder vorhandene nutzen

Port 4001 ist oft schon belegt, weil der Mensch `next dev` laufen hat. Diesen Server **nicht
beenden**, sondern einfach mitbenutzen:

```bash
ss -ltnp | grep ':4001 '           # laeuft schon? -> direkt zu Schritt 2
```

Laeuft nichts, eine eigene Instanz starten. Laeuft schon etwas, eine zweite auf 4011 starten
(dann im Treiber `4011` statt `4001` verwenden):

```bash
cd frontend && (nohup npx next dev -H 127.0.0.1 -p 4011 > /tmp/nio-ui.log 2>&1 &)
timeout 90 bash -c 'until curl -sf -o /dev/null http://127.0.0.1:4011/ops; do sleep 1; done'
```

Stoppen, und zwar nur die eigene Instanz:

```bash
kill $(ss -ltnp 'sport = :4011' | grep -o 'pid=[0-9]*' | head -1 | cut -d= -f2)
git checkout -- frontend/next-env.d.ts
```

### 2. UI steuern

Dieser Lauf wurde verifiziert: Ops-Grid oeffnen, Widget-Galerie oeffnen, Template hydrieren,
dann ein Screenshot von Apollo.

```bash
node .claude/skills/run-nio/driver.mjs <<'EOF'
nav http://127.0.0.1:4001/ops
wait-text Add widget
click text=Add widget
wait-sel [role=dialog]
sleep 800
shot ops-gallery
click text=Hydrate
sleep 800
press Escape
sleep 800
shot ops-hydrated
nav http://127.0.0.1:4001/apollo
sleep 2000
shot apollo
errors
EOF
```

Screenshots landen unter `/tmp/nio-shots/<name>.png` (`NIO_SHOTS` aendert das). Schlaegt ein
Befehl fehl, endet der Treiber mit Exit 1. Die Ausgabe zeigt `FEHLER: ...` pro Befehl.

| Befehl | Wirkung |
|---|---|
| `nav <url>` | laden, auf `load` warten |
| `wait-text <text>` / `wait-sel <sel>` | bis zu 30 s warten |
| `click <sel>` | echter Mausklick in die Mitte. `<sel>` = CSS oder `text=<Text>` |
| `type <css> <text>` | anklicken und Text einfuegen (nur CSS-Selektor ohne Leerzeichen) |
| `press Enter\|Tab\|Escape` | Taste druecken |
| `eval <js>` / `text` | Ausdruck auswerten bzw. `body.innerText` ausgeben |
| `shot [name]` / `size <w> <h>` | Screenshot / Viewport (Default 1440x900) |
| `sleep [ms]` / `errors` | warten / Konsolenfehler und Exceptions ausgeben |

### 3. Orchestrator (Python-Kern), CLI

```bash
python3 -m orchestrator status
python3 -m orchestrator --json intent --op sys.echo --limb echo --param message=hallo-nio --title smoke --dispatch
```

Der zweite Befehl schickt einen echten Auftrag an den Limb `echo`. Erwartet wird
`"output": {"echo": "hallo-nio", ...}` und Exit 0. Das Archiv liegt danach unter `runtime/archive/<datum>/`.

### 4. TS-API (Port 4000)

```bash
HOST=127.0.0.1 PORT=4000 nohup node dist/server.js > /tmp/nio-api.log 2>&1 &
timeout 20 bash -c 'until curl -sf http://127.0.0.1:4000/health >/dev/null; do sleep 0.5; done'
curl -s http://127.0.0.1:4000/health
curl -s -X POST http://127.0.0.1:4000/api/task -H 'content-type: application/json' \
  -d '{"taskDescription":"Solve the 0/1 knapsack problem with dynamic programming.","isComplexWorkflow":true,"domainHint":"dev_dp","algorithmTag":"knapsack_01","politenessTier":"neutral"}'
```

Erwartet wird `{"status":"ok",...}` und ein JSON mit `"coreNodeId":"deterministic-core"`.

### Direkter Aufruf (ohne laufende Dienste)

Den Vault-Index (Obsidian unter `workspace/obsidian`, SQLite FTS5) durchsucht man direkt.
MCP und localhost sind dafuer nicht noetig:

```bash
python3 -c "
from pathlib import Path
from limbs.vault_limb import VaultStore
s = VaultStore.locate(Path('.').resolve(), Path('runtime'))
print([n['path'] for n in s.search('Langfuse', limit=3)['notes']])"
```

## Run (human path)

`npm --prefix frontend run dev` (Port 4001) und `npm start` (baut und startet die API auf 4000).
Beides sind Vordergrundprozesse, man beendet sie mit Ctrl-C.

## Test

```bash
python3 -W error::ResourceWarning -m unittest discover -s tests -t . -q 2>&1 | grep -E '^(Ran|OK|FAILED)'
node frontend/scripts/ui-test.mjs 2>&1 | grep -E '^ℹ (tests|pass|fail)'
```

Stand 2026-12-18: `Ran 909 tests`, `OK (skipped=10)`, etwa 55 s. UI: 235/235 pass, etwa 15 s.
Das komplette Tor ist `make check`.

## Gotchas

- **Kein `chromium-cli`, kein `xvfb`, kein Playwright** auf diesem Rechner. Deshalb startet der
  Treiber `google-chrome --headless=new` selbst und spricht CDP ueber Node-Bordmittel. Anderes
  Chrome: `NIO_CHROME=/snap/bin/chromium`. CDP-Port belegt: `NIO_CDP_PORT=9444`.
- **Port 4001 gehoert meist dem Menschen.** Dort laeuft `next-server` aus seiner Sitzung. Nicht
  per `kill` freimachen, sondern mitbenutzen oder eine zweite Instanz auf 4011 starten (laeuft
  problemlos parallel).
- **`next dev` aendert `frontend/next-env.d.ts`** (Import auf `.next/dev/types/...`). Nach dem Stoppen
  der eigenen Instanz `git checkout -- frontend/next-env.d.ts`, damit der Tree sauber bleibt.
- **Ops-Grid laedt in Stufen.** Direkt nach `nav` steht oben `CONNECTING`, und das erste Widget ist
  abgedunkelt. `wait-text Add widget` vor dem ersten Klick ist Pflicht.
- **Die Widget-Galerie faehrt von rechts herein.** Ein Screenshot direkt nach `wait-sel [role=dialog]`
  schneidet sie ab, deshalb erst `sleep 800`.
- **`click text=Hydrate` trifft immer das erste Template** (TPL_01 Market Breadth Radar). Andere
  Karten erreicht man per `eval`.
- **`LIVE-FEHLER` und „Live-Marktdaten nicht erreichbar“ sind kein Bug des Laufs.** Ohne Marktdaten-
  Anbindung zeigen die Markt-Widgets das absichtlich so, es gibt keinen Simulations-Fallback. Die Galerie,
  das Hydrieren und Apollo funktionieren trotzdem.
- **Die Testausgabe ist laut.** Die Suite druckt argparse-Hilfen und `[not-aus]`-Zeilen. Das sind
  gewollte Tests, keine Fehler. Massgeblich sind nur `Ran`/`OK`.
- **`POST /api/task` schreibt `data/learning/state.json`.** Die Datei ist gitignored und taucht in
  `git status` nicht auf.
- **`--json` ist nur stdout.** Der Orchestrator streamt zusaetzlich jedes Event (`intent.accepted`,
  `timer.armed`, `limb.spawned` ...) als JSON-Zeile auf stderr. `2>/dev/null` oder `--quiet` vor dem
  Subcommand liefern ein sauberes Result zum Parsen.
- **Intent-Dispatch legt Archivdateien an** (`runtime/archive/...`). `runtime/` ist nicht versioniert.

## Troubleshooting

- **Screenshot zeigt die Galerie halb ausserhalb des Bildes**: Die Slide-in-Animation laeuft noch.
  `sleep 800` vor `shot`.
- **`FEHLER: Timeout: Chrome-DevTools-Port`**: Chrome startet nicht, oder der Port 9333 ist belegt.
  Abhilfe: `NIO_CDP_PORT=9444` bzw. `NIO_CHROME` auf ein vorhandenes Binary setzen.
