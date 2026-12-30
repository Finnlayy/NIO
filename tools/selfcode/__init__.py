"""Self-Code-Verifikationsloop (Direktive v8.3) -- das Paket, das E.D.I.T.H. und Nexus traegt.

Rollen der Direktive und wo sie in diesem Repo leben (keine Parallel-Infrastruktur):

| Rolle (Direktive v8.3)            | Modul                                         | Aufgabe |
|------------------------------------|-----------------------------------------------|---------|
| **E.D.I.T.H.** (Ring-1, primaer)   | :mod:`tools.selfcode.sandbox_gate`            | Sandbox-Gate: Policy -> Compile -> Unittest -> Smoke auf dem committeten Worktree-Stand |
| **Nexus** (Telemetrie/Audit)       | :mod:`tools.selfcode.nexus`                   | Append-only ExecutionLedger ``runtime/ledger/execution.jsonl`` + Spiegel in ``runtime/system.log`` |
| **Ciel** (Ring-0, Lebenszyklus)    | ``orchestrator/kanban/dispatcher.py`` (Gate + Merge, fail-closed), ``apollo/ciel/`` | PLAN -> BACKUP/Worktree -> PATCH -> VERIFY -> PROMOTE (``merge --no-ff``) oder ROLLBACK (Branch ``kanban/rejected/<run>``) |
| **Noir** (Blast-Radius)            | ``core/policy.py`` (Globs) + Policy-Stufe des Gates | GREEN (``workspace/*``) / YELLOW (``allowed_repo_globs``) / RED (``human_only_globs``: STOP + HITL) |
| **L.I.L.I.T.H.** (Fallback)        | ``orchestrator/refinement.py`` (Vault, geparkte Limbs), Kanban-Circuit-Breaker | Absturzvektor aus dem Gate-Report (``unittest.tail``), parken statt löschen, Retry ueber den Breaker |

Der Vertrag zwischen Dispatcher und Gate: Exit ``0`` gruen, ``1`` rot (``failed_stage`` entscheidet ueber
Retry oder Parken), ``2`` ungueltiger Aufruf; genau eine JSON-Zeile auf stdout. Fehlt das Skript, ist
das Gate rot -- es gibt keinen Weg um die Pruefung herum.

Stand der Evidence (1.12.2026, dieses Checkout): Dispatcher-Gate aus ``claude/project-thread-ljwlnj``
(``8fc1e24``, ``9b23257``) uebernommen; ``sandbox_gate.py`` nach dem im NIO-Notebook (Drive,
``12_Status_in_Arbeit.md``) dokumentierten Design implementiert und gegen den Dispatcher-Vertrag
getestet (``tests/test_selfcode_sandbox_gate.py``). Details: ``docs/SELFCODE.md``.
"""

from __future__ import annotations

#: Version der Direktive, die dieses Paket implementiert.
SELF_CODE_VERSION = "8.3"

__all__ = ["SELF_CODE_VERSION"]
