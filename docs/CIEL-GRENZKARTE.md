# CIELs Grenzkarte: ein Echo-Auftrag

Diese Karte beschreibt die Manas-Brücke auf dem aktuellen `main`: Text rein,
aktiver Limb raus, Result über den Orchestrator. Sie gilt für den deterministischen
Pfad ohne Modell und ohne externe Dienste.

| Übergabe | Verantwortung | Nachweis |
|---|---|---|
| Text → Auswahl | `CielOrchestratorBridge.execute_request` übergibt den Text an `CapabilityResolver.resolve`. Analyse, Katalogsuche und Sicherheitsentscheidung laufen deterministisch. | `tests/test_manas_ciel_bridge.py`: `sys.ping` → `echo.sys.ping`, grüner Blast Radius. |
| Auswahl → CIEL-Handler | `ensure_ciel` spiegelt aktive Limbs mit `limb_executor` in die Cold-Storage-Registry. Die Bridge ruft das gewählte Werkzeug über `SandboxAgent.execute_tool` auf. | Derselbe Test prüft `tool_calls` indirekt über den erfolgreichen Echo-Lauf. Ohne Executor bleibt die Spiegelung schema-only. |
| Handler → Orchestrator → Echo-Limb | Der Callback `_dispatch_limb` baut den NEU-Intent. `Orchestrator.dispatch` stellt ihn zu und startet den Limb als Subprozess. | Echo-Result mit `status=success` und unveränderter `message`. |
| Resultat → Archiv und Antwort | Der Orchestrator archiviert Intent und Result. Die Bridge formatiert `final_answer` aus dem Result. | Der Testlauf nutzt ein eigenes `runtime/`-Verzeichnis und prüft, dass dort ein Archiv entsteht. |
| Bericht → Bedienoberfläche | Die CLI `python3 -m orchestrator.ciel_bridge` gibt JSON oder Text aus. Apollo im Browser spricht weiter `/api/apollo` an. | CLI und Browser-Route sind getrennte Einstiege. Die Bridge ist über die CLI und die Python-API erreichbar. |

Fail-closed bleibt: Sprach-Freigaben, geplante Limbs und Read-only-Schreibpfade
werden blockiert. Accessories entstehen nur unter dem konfigurierten Workspace
und werden nicht still nach `limbs/registry.json` befördert.
