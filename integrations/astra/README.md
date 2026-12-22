# ASTRA × NIO — 10 getrennte ChatGPT-Plugin-Pakete

**Status: v0.1 – generierbare Skills-only-Pakete als Quellcode, noch keine Installation in ChatGPT und keine produktiven MCP-Endpunkte.**

Diese Implementierung nutzt **den bestehenden NIO/NEU-Orchestrator**. Sie ersetzt nicht die NIO-Limbs, das `neu/intent`-Protokoll oder das Operationsregister.

## Plugins

1. `astra-stock-desk` — Stock Trading Desk
2. `astra-crypto-desk` — Crypto Desk 24/7
3. `astra-prediction-desk` — Prediction Market Desk
4. `astra-viral-engine` — Viral Content Engine
5. `astra-deep-research` — Deep Research Analyst
6. `astra-lead-generation` — Lead-Gen & Outreach
7. `astra-youtube-studio` — Faceless YouTube Studio
8. `astra-saas-builder` — Micro-SaaS Builder
9. `astra-product-hunter` — E-com Product Hunter
10. `astra-automation-agency` — AI Automation Agency

## Benutzung

```bash
cd integrations/astra
python3 build.py                         # erzeugt dist/ mit 10 eigenständigen plugin.json + SKILL.md
python3 -m unittest -v test_astra.py     # Tests
python3 nio_adapter.py --nio-root ../.. list
python3 nio_adapter.py --nio-root ../.. run --op sys.echo --goal 'ASTRA Adapter testen' --params '{"message":"Hallo NIO"}'
```

Für die tatsächliche Installation müssen die erstellten Pakete in einer unterstützten ChatGPT-Plugin-Entwicklungsoberfläche hinzugefügt werden. Skills-only-Pakete brauchen keinen MCP-Server. **Für Live-Daten und echte orchestrierte ChatGPT-Tool-Aufrufe** ist als nächster Schritt ein authentifizierter, sicher erreichbarer MCP-Server nötig, der den NIO-Orchestrator intern aufruft. Die lokale CLI ist kein ChatGPT-MCP-Server.

## Sicherheitsgrenzen

`nio_adapter.py` lässt ausschließlich explizit erlaubte, laut NIO-Register aktive, read-only Operationen zu. Kein Shell-Zugriff über Benutzerparameter, keine Echtgeldorder, kein automatischer Mailversand, kein autonomes Posten, kein Deployment. Der NIO-Orchestrator ist zuständig für Intent-IDs, Timer, Result-Envelopes und Audit-Log. `sys.echo` prüft nur den Roundtrip, keine Produktfunktion.

## Nächste Ausbaustufe

1. 10 Pakete in ChatGPT lokal prüfen (Aktivierung + Negativfälle).
2. NIO MCP Gateway mit OAuth/Autorisation, per-Tool-Berechtigungen und Protokoll-Validierung.
3. Fachlich belastbare Executor pro Plugin an bestehende NIO-Limbs anbinden, keine Scheinergebnisse.
4. Content-Pipeline zuerst: Research → Script → Human Review → CapCut Asset-Export → Freigabe.
5. Erst nach QA und Installation gegebenenfalls Veröffentlichung im öffentlichen Verzeichnis beantragen.
