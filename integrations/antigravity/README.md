# NIO × Antigravity

Macht Ciel und die NIO-Agenten für Googles
[Antigravity-Agenten](https://aistudio.google.com/docs/antigravity-agent#mcp-servers)
nutzbar. Stdlib-only, Ausführung immer über den normalen NIO-Job-Pfad.

```bash
python3 -m integrations.antigravity tools                       # was ist freigegeben?
export GEMINI_API_KEY=...                                       # aus Google AI Studio
python3 -m integrations.antigravity ask "Welche NIO-Agenten gibt es?"
```

## Zwei Wege

| Weg | Wie | Offener Zugang aus dem Internet |
|---|---|---|
| **Function-Modus** (Standard) | Antigravity fordert ein Werkzeug an, NIO führt es lokal aus und schickt das Ergebnis | nein |
| **MCP-Modus** (`--mcp-url`) | Google ruft den NIO-MCP-Server direkt auf (Streamable HTTP) | ja, per HTTPS-Tunnel |

```bash
export NIO_MCP_TOKEN=$(openssl rand -hex 32)
python3 -m integrations.antigravity serve                       # nur 127.0.0.1:8765
# HTTPS-Tunnel auf 127.0.0.1:8765 einrichten, dann:
python3 -m integrations.antigravity ask "..." --mcp-url https://<tunnel>/mcp
```

## Werkzeuge und Grenzen

- `nio_agents` listet Ciel und alle Limbs mit Status, `ciel_find_tools` lässt Ciel
  passende Werkzeuge auswählen. Dazu kommen die Operationen, die der ASTRA-Adapter
  (`integrations/astra/nio_adapter.py`) als nur lesend freigibt.
- Schreibende Operationen, Shell und REA sind sichtbar, aber **nicht aufrufbar**.
- Ergebnisse gehen an Google. Private Inhalte sind deshalb aus und brauchen eine
  Freigabe je Operation: `--allow-private vault.search` (auch `trading.status`,
  `trading.lake_summary`), jeweils vor dem Unterbefehl.
- Der MCP-Server startet nicht ohne Token (mindestens 32 Zeichen) und weist
  Browser-Anfragen (`Origin`) ab. Das Token wird im MCP-Modus an Google übergeben.
- Antigravity ist eine Preview (`antigravity-preview-09-2026`); Läufe kosten Tokens.
