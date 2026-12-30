# Legacy-Snapshots

Diese Ordner halten Branch-Staende, die keine gemeinsame Git-Geschichte mit
`main` haben. Ein direkter Merge haette den aktuellen NIO-Baum ersetzt.

- `monorepo-workspace/` — aeltere Plattformquelle (`nio/`, `twin/`)
- `omega-nio-complete/` — OMEGA-NIO-Konsole (Judge, Swarm, Kraken-CLI)

Der laufende Stand bleibt der Baum ausserhalb von `legacy/`.
