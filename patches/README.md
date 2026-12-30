# Patches

## Self-Code-Loop v8.3 — RED-Staging (Constitution Guard)

`2026-12-01-selfcode-constitution-guard.patch` und `2026-12-01-selfcode-phase1-flags.patch`
betreffen Dateien unter dem Constitution Guard (`neu.config.json`, `core/config.py`). Sie
sind **nicht angewendet** und werden erst nach menschlicher Freigabe angewendet
(`approved_by="human"`, Ticket: `2026-12-01-selfcode-approval-ticket.json`). Beide sind gegen
`38da9da191b207f03cfd101148790dcf6b0d19e7` geprüft (`git apply --check`).

```bash
git apply --check patches/2026-12-01-selfcode-constitution-guard.patch   # Empfehlung: freigeben
git apply patches/2026-12-01-selfcode-constitution-guard.patch
make compile && make selfcode-gate && make test-core                       # Pflicht nach dem Apply
```

Das Flag-Patch (`allow_shell_ops`/`allow_test_ops` → `true`) ist ohne Handler für
`shell.exec`/`test.run` wirkungslos und sollte erst zusammen mit einem Limb freigegeben
werden, der `test.run` an `tools/selfcode/sandbox_gate.py` delegiert. Hintergrund:
`docs/SELFCODE.md`, Abschnitt 5.

## Sigma runtime patch (work in progress)

`sigma-runtime.patch` applies to Sigma commit
`40720b6657b70cf39c51b26c7c25d5d597056844` with `git apply` from the Sigma
repository root. Sigma under `workspace/` is ignored by NIO, so the patch is the
tracked copy of these changes.

This patch is **not a complete implementation of Phase 0**: Redis-backed daily
PnL and a secure frontend flow for releasing the safety switch are outstanding.
Do not treat it as a production-ready safety implementation. Phases 1–5 and the
hybrid polling/SSE control plane are also outstanding.

Applied to `workspace/sigma` on 2026-11-02 with `patch -p1` (that directory has
no git repository of its own). The patch also updates
`tests/test_api_contract.py`, because releasing the safety switch now needs the
operator token. Backup of the state before: `~/nio-sicherung/`. The token lives
in `~/.config/nio/sigma.env`, not in this repository.
