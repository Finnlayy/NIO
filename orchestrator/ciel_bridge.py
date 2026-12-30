"""Bruecke: Apollo UI -> Ciel JIT (Manas: Ciel / E.D.I.T.H. / L.I.L.I.T.H.) -> Orchestrator & Limbs.

Schliesst die im Graphify-Bericht nachgewiesene Luecke zwischen den drei Inseln:
1. ``frontend/src/apollo/`` (Push-to-Talk & Terminal)
2. ``apollo/ciel/`` (``ColdStorageRegistry``, ``NCMGate``, ``SandboxAgent``, ``CielTelemetryPublisher``)
3. ``orchestrator/`` + ``limbs/`` (``Orchestrator``, ``LimbRegistry``, ``CapabilityResolver``, ``LimbFactory``)

Jede Anfrage durchlaeuft die vier Primordials:
* **ROUGE** — Analyse & RGCCO-Triage
* **BLANCHE** — Recherche in aktiven Limbs, Toolbox-Katalog, Accessories & Ciel Cold-Storage
* **NOIR** — Blast-Radius-Gate (``green`` / ``yellow`` / ``red``), fail-closed, keine Sprach-Freigaben
* **JAUNE** — Echte Ausfuehrung ueber den passenden aktiven Limb **oder**
  Neuerstellung + Verifikation eines Accessories unter ``workspace/limbs/``

CLI-Aufruf::

    python3 -m orchestrator.ciel_bridge --text "Such im Vault nach NIO" --source voice --json
    python3 -m orchestrator.ciel_bridge --status --json
    python3 -m orchestrator.ciel_bridge --accessories --json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from apollo.ciel import (
    CielLayer,
    ColdStorageRegistry,
    KernelId,
    ManasExecutionReport,
    PrimordialStep,
    ToolCall,
    build_ciel_layer,
)
from core.config import NeuConfig
from core.kernel import Kernel
from orchestrator.capability_resolver import CapabilityResolver
from orchestrator.limb_factory import LimbFactory
from orchestrator.runner import LimbRegistry, Orchestrator

__all__ = ["CielOrchestratorBridge", "derive_params_for_operation", "main"]

_DEFAULT_UDS_SOCKET = "runtime/telemetry.sock"


_VAULT_COMMAND_RE = re.compile(
    r"^(?:bitte\s+|please\s+)?(?:vault[.\s]+search|such(?:e|en)?|search|find(?:e|en)?|recall)\b[:\s]*",
    re.IGNORECASE,
)
_VAULT_PLACE_RE = re.compile(
    r"^(?:(?:im|in|dem|den|the|my|meinem)\s+)*(?:vault|obsidian)\b[:\s]*(?:search\b[:\s]*)?",
    re.IGNORECASE,
)
_VAULT_PREP_RE = re.compile(r"^(?:nach|for|about|über|ueber)\s+", re.IGNORECASE)
_VAULT_SUFFIX_RE = re.compile(r"\s+(?:im|in)\s+(?:the\s+|dem\s+|meinem\s+)?(?:vault|obsidian)$", re.IGNORECASE)


def _vault_query(text: str) -> str:
    """Entfernt die Befehlsphrase einer Vault-Suche und liefert nur den Suchbegriff."""
    query = _VAULT_COMMAND_RE.sub("", text, count=1)
    query = _VAULT_PLACE_RE.sub("", query, count=1)
    if query != text:
        query = _VAULT_PREP_RE.sub("", query, count=1)
    query = _VAULT_SUFFIX_RE.sub("", query.strip(" .,!?;:")).strip(" .,!?;:")
    return query or text


def _limb_outcome(payload: Any) -> tuple[bool, str]:
    """Bewertet ein Limb-Result: nur ``success`` gilt als vollstaendiger Erfolg."""
    if not isinstance(payload, Mapping) or payload.get("protocol") != "neu/result":
        return True, ""
    status = payload.get("status")
    if status == "success":
        return True, ""
    report = payload.get("status_report")
    if status == "partial" and isinstance(report, Mapping):
        remaining = ", ".join(str(item) for item in report.get("remaining") or [])
        explanation = str(report.get("explanation") or "Teilergebnis")
        return False, f"partial: {explanation}" + (f" Offen: {remaining}." if remaining else "")
    err_obj = payload.get("error") or {}
    message = err_obj.get("message") if isinstance(err_obj, Mapping) else err_obj
    return False, str(message or status or "Fehler")


def derive_params_for_operation(
    operation: str,
    text: str,
    explicit_params: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Leitet sichere, minimale Parameter fuer eine erkannte Operation aus Sprache/Text ab."""
    params = dict(explicit_params or {})
    clean = (text or "").strip()

    if operation == "vault.search" and "query" not in params:
        # "Such im Vault nach X" / "find in vault X" / "vault search X"
        params["query"] = _vault_query(clean)
        params.setdefault("limit", 8)
    elif operation == "vault.capture" and "text" not in params:
        match = re.search(r"(?:notier(?:e|en)?|speicher(?:e|n)?|merke?|capture|note)[:\s]+(.+)$", clean, re.IGNORECASE)
        params["text"] = (match.group(1) if match else clean).strip()
        params.setdefault("source", "apollo")
    elif operation == "vault.read" and "path" not in params:
        match = re.search(r"([A-Za-z0-9_./-]+\.md)", clean)
        if match:
            params["path"] = match.group(1)
    elif operation == "sys.echo" and "message" not in params:
        match = re.search(r"(?:echo|wiederhole|repeat|sag(?:e)?)[:\s]+(.+)$", clean, re.IGNORECASE)
        params["message"] = (match.group(1) if match else clean).strip()
    elif operation == "toolbox.search" and "query" not in params:
        match = re.search(r"(?:nach|for|zu|about)\s+(.+)$", clean, re.IGNORECASE)
        params["query"] = (match.group(1) if match else "").strip(" .,!?;:")
        params.setdefault("limit", 10)
    elif operation == "toolbox.describe" and "tool" not in params:
        match = re.search(r"\b([a-z0-9_]+\.[a-z0-9_]+)\b", clean, re.IGNORECASE)
        if match:
            params["tool"] = match.group(1)
    elif operation == "fs.list" and "path" not in params:
        params["path"] = "."
    elif operation.endswith(".run") and "objective" not in params:
        params["objective"] = clean
        params.setdefault("payload", {"raw_text": clean})
    return params


class CielOrchestratorBridge:
    """Verdrahtet Manas: Ciel (Apollo) mit Ciel JIT und dem echten NEU-Orchestrator."""

    def __init__(
        self,
        config: NeuConfig | None = None,
        *,
        orchestrator: Orchestrator | None = None,
        limb_registry: LimbRegistry | None = None,
        limb_factory: LimbFactory | None = None,
        uds_socket: str | Path | None = None,
    ) -> None:
        self.config = config or NeuConfig.load()
        self.repo_root = self.config.repo_root
        self.kernel_core = Kernel(self.config)
        self.limb_registry = limb_registry or LimbRegistry(self.config)
        self.orchestrator = orchestrator or Orchestrator(self.config, registry=self.limb_registry)
        self.limb_factory = limb_factory or LimbFactory(config=self.config)
        self.uds_socket = uds_socket
        self._ciel: CielLayer | None = None
        self.resolver = CapabilityResolver(
            self.config,
            limb_registry=self.limb_registry,
            limb_factory=self.limb_factory,
        )

    async def ensure_ciel(self) -> CielLayer:
        """Initialisiert Ciel mit echten, ausfuehrbaren Limb- und Accessory-Handlern."""
        if self._ciel is not None:
            return self._ciel
        sock = Path(self.uds_socket) if self.uds_socket else (self.repo_root / _DEFAULT_UDS_SOCKET)
        use_sock: Path | None = sock if sock.exists() else None
        ciel = await build_ciel_layer(
            limb_registry=self.limb_registry,
            operation_schemas=self.resolver.operations_map(),
            limb_executor=self._dispatch_limb,
            uds_socket=use_sock,
        )
        # Verifizierte Accessories aus workspace/limbs/ ebenfalls als ausfuehrbare Ciel-Tools einhaengen.
        self._register_accessories_into_ciel(ciel.registry)
        self._ciel = ciel
        self.resolver.cold_storage = ciel.registry
        return ciel

    def _register_accessories_into_ciel(self, registry: ColdStorageRegistry) -> int:
        added = 0
        for slug, acc in self.limb_factory.load_accessories().items():
            if not acc.get("verified"):
                continue
            op = str(acc.get("operation") or f"{slug}.run")
            tool_name = f"{slug}.{op}"
            if tool_name in registry:
                continue

            def _make_handler(_slug: str, _op: str):
                def _run(arguments: dict[str, Any]) -> dict[str, Any]:
                    return self.limb_factory.execute_accessory(_slug, _op, arguments)

                return _run

            registry.register(
                {
                    "name": tool_name,
                    "description": f"[accessory:{slug}] {acc.get('description', '')}".strip(),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "objective": {"type": "string", "description": "Aufgabenbeschreibung"},
                            "payload": {"type": "object", "description": "Eingabedaten"},
                        },
                    },
                    "is_deterministic": True,
                    "meta": {"limb": slug, "operation": op, "status": "accessory", "risk": "read"},
                },
                handler=_make_handler(slug, op),
                origin="accessory",
                persist=False,
            )
            added += 1
        return added

    def _dispatch_limb(self, limb_name: str, operation: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """Fuehrt einen aktiven NEU-Limb echt ueber den Orchestrator aus (Intent -> Result)."""
        intent = self.kernel_core.build_intent(
            operation=operation,
            params=dict(arguments or {}),
            limb=limb_name,
            goal=f"Ciel JIT bridge: {operation}",
        )
        attempt = self.orchestrator.dispatch(intent)
        res = attempt.result
        return {
            "protocol": "neu/result",
            "status": res.status,
            "limb": limb_name,
            "operation": operation,
            "intent_id": intent.intent_id,
            "job_id": intent.job_id,
            "output": dict(res.output or {}),
            "error": dict(res.error) if res.error else None,
            "status_report": res.status_report.to_dict() if res.status_report else None,
            "duration_ms": res.duration_ms,
        }

    # ------------------------------------------------------------ Hauptfluss
    async def execute_request(
        self,
        text: str,
        *,
        kernel: KernelId | None = None,
        source: str = "typed",
        params: Mapping[str, Any] | None = None,
        auto_create_limb: bool = True,
        allow_write: bool = True,
        preferred_limb_name: str | None = None,
    ) -> ManasExecutionReport:
        """Fuehrt den kompletten Manas: Ciel -> ROUGE/BLANCHE/NOIR/JAUNE Zyklus aus."""
        started = time.monotonic()
        ciel = await self.ensure_ciel()
        plan = self.resolver.resolve(
            text,
            kernel=kernel,
            source=source,
            auto_create_limb=auto_create_limb,
            allow_write=allow_write,
        )
        trace = list(plan.trace)
        active_kernel: KernelId = kernel or plan.analysis.suggested_kernel

        # --- NOIR blockiert ---
        if plan.decision == "blocked":
            trace.append(
                PrimordialStep(
                    role="JAUNE",
                    status="skipped",
                    summary="Keine Ausfuehrung: durch NOIR fail-closed blockiert.",
                    evidence=[],
                    duration_ms=0,
                )
            )
            return ManasExecutionReport(
                ok=False,
                kernel=active_kernel,
                decision="blocked",
                analysis=plan.analysis,
                research_options=plan.options,
                chosen_option=plan.chosen,
                blast_radius=plan.blast_radius,
                blocked_reason=plan.blocked_reason,
                path="noir_blocked",
                tool_calls=[],
                result=None,
                primordial_trace=trace,
                final_answer=f"[NOIR BLOCKIERT] {plan.blocked_reason}",
                model="ciel-deterministic-gate",
                provider="nio-orchestrator",
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )

        # --- JAUNE Fall A: Passender aktiver Limb / Accessory existiert ---
        if plan.decision == "use_existing_limb" and plan.chosen is not None:
            t_exec = time.monotonic()
            chosen = plan.chosen
            call_params = derive_params_for_operation(chosen.operation, text, params)
            tool_name = chosen.identifier
            tool_result = await ciel.agent.execute_tool(
                ToolCall(id="ciel-bridge-1", name=tool_name, arguments=call_params)
            )
            exec_ms = int((time.monotonic() - t_exec) * 1000)

            if not tool_result.ok:
                trace.append(
                    PrimordialStep(
                        role="JAUNE",
                        status="failed",
                        summary=f"Ausfuehrung von {tool_name} fehlgeschlagen: {tool_result.error}",
                        evidence=[f"tool={tool_name}"],
                        duration_ms=exec_ms,
                    )
                )
                return ManasExecutionReport(
                    ok=False,
                    kernel=active_kernel,
                    decision="use_existing_limb",
                    analysis=plan.analysis,
                    research_options=plan.options,
                    chosen_option=chosen,
                    blast_radius=plan.blast_radius,
                    path="orchestrator_limb",
                    tool_calls=[tool_name],
                    result=tool_result.error,
                    primordial_trace=trace,
                    final_answer=f"Limb '{chosen.limb}' ({chosen.operation}) schlug fehl: {tool_result.error}",
                    model="ciel-jit",
                    provider="nio-orchestrator",
                    elapsed_ms=int((time.monotonic() - started) * 1000),
                )

            payload = tool_result.result
            inner_ok, inner_err = _limb_outcome(payload)

            trace.append(
                PrimordialStep(
                    role="JAUNE",
                    status="ok" if inner_ok else "failed",
                    summary=(
                        f"Limb '{chosen.limb}' -> {chosen.operation} erfolgreich ausgefuehrt."
                        if inner_ok
                        else f"Limb '{chosen.limb}' meldete {inner_err or 'Fehler'}."
                    ),
                    evidence=[f"source={chosen.source}", f"tool={tool_name}", f"elapsed_ms={exec_ms}"],
                    duration_ms=exec_ms,
                )
            )
            answer = _format_limb_answer(chosen.limb, chosen.operation, payload, inner_ok, inner_err)
            return ManasExecutionReport(
                ok=inner_ok,
                kernel=active_kernel,
                decision="use_existing_limb",
                analysis=plan.analysis,
                research_options=plan.options,
                chosen_option=chosen,
                blast_radius=plan.blast_radius,
                path="system1_bypass" if chosen.blast_radius == "green" else "orchestrator_limb",
                tool_calls=[tool_name],
                result=payload,
                primordial_trace=trace,
                final_answer=answer,
                model="ciel-jit",
                provider="nio-orchestrator",
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )

        # --- JAUNE Fall B: Kein aktiver Limb passt -> L.I.L.I.T.H. baut verifiziertes Accessory ---
        active_kernel = "LILITH"
        t_synth = time.monotonic()
        accessory = self.limb_factory.create_and_verify(
            text,
            preferred_name=preferred_limb_name,
            source=source,
        )
        synth_ms = int((time.monotonic() - t_synth) * 1000)

        if not accessory.verified:
            trace.append(
                PrimordialStep(
                    role="JAUNE",
                    status="failed",
                    summary=f"Accessory '{accessory.limb_name}' konnte nicht verifiziert werden: {accessory.verification_note}",
                    evidence=[accessory.entrypoint, accessory.test_path],
                    duration_ms=synth_ms,
                )
            )
            return ManasExecutionReport(
                ok=False,
                kernel=active_kernel,
                decision="create_new_limb",
                analysis=plan.analysis,
                research_options=plan.options,
                chosen_option=None,
                blast_radius="yellow",
                path="limb_factory",
                tool_calls=[],
                result=None,
                created_accessory=accessory,
                primordial_trace=trace,
                final_answer=f"Neues Accessory '{accessory.limb_name}' gescheitert: {accessory.verification_note}",
                model="lilith-limb-factory",
                provider="nio-orchestrator",
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )

        # Neues verifiziertes Accessory sofort in Ciel JIT registrieren und ausfuehren!
        self._register_accessories_into_ciel(ciel.registry)
        tool_name = f"{accessory.limb_name}.{accessory.operation}"
        run_params = derive_params_for_operation(accessory.operation, text, params)
        exec_res = await ciel.agent.execute_tool(ToolCall(id="ciel-acc-1", name=tool_name, arguments=run_params))
        acc_ok = exec_res.ok and _limb_outcome(exec_res.result)[0]
        trace.append(
            PrimordialStep(
                role="JAUNE",
                status="created" if acc_ok else "failed",
                summary=(
                    f"Neues Accessory '{accessory.limb_name}' erstellt, verifiziert ({accessory.verification_note}) "
                    f"und ueber Ciel JIT ausgefuehrt."
                ),
                evidence=[accessory.entrypoint, accessory.test_path, accessory.manifest_path],
                duration_ms=synth_ms,
            )
        )
        return ManasExecutionReport(
            ok=acc_ok,
            kernel=active_kernel,
            decision="create_new_limb",
            analysis=plan.analysis,
            research_options=plan.options,
            chosen_option=None,
            blast_radius="yellow",
            path="limb_factory",
            tool_calls=[tool_name],
            result=exec_res.result if exec_res.ok else exec_res.error,
            created_accessory=accessory,
            primordial_trace=trace,
            final_answer=(
                f"Kein passender Limb vorhanden — L.I.L.I.T.H. hat das neue Accessory "
                f"'{accessory.limb_name}' unter {accessory.entrypoint} erstellt, verifiziert "
                f"({accessory.verification_note}) und ausgefuehrt. Fuer die dauerhafte Aufnahme in "
                "limbs/registry.json ist eine getippte Freigabe noetig (Patch im Manifest)."
            ),
            model="lilith-limb-factory",
            provider="nio-orchestrator",
            elapsed_ms=int((time.monotonic() - started) * 1000),
        )

    def status_snapshot(self) -> dict[str, Any]:
        """Liefert den echten Laufzeit-Status der Bruecke (aktive Limbs & Accessories)."""
        limbs = [
            {
                "name": spec.name,
                "status": spec.status,
                "usable": spec.usable,
                "operations": list(spec.operations),
            }
            for name in self.limb_registry.names()
            if (spec := self.limb_registry.get(name)) is not None
        ]
        accessories = list(self.limb_factory.load_accessories().values())
        return {
            "ok": True,
            "bridge": "apollo -> ciel -> orchestrator -> limbs",
            "kernels": ["EDITH", "LILITH"],
            "primordials": ["ROUGE", "BLANCHE", "NOIR", "JAUNE"],
            "active_limbs": sum(1 for item in limbs if item["usable"]),
            "total_limbs": len(limbs),
            "limbs": limbs,
            "accessories_count": len(accessories),
            "accessories": accessories,
        }


def _format_limb_answer(limb: str, operation: str, payload: Any, ok: bool, err: str) -> str:
    if not ok:
        return f"[{limb}.{operation}] Fehler: {err or 'unbekannt'}"
    output = payload.get("output") if isinstance(payload, Mapping) and "output" in payload else payload
    if isinstance(output, Mapping):
        if operation == "vault.search":
            notes = output.get("notes") or []
            if not notes:
                return f"Im Vault keine Treffer gefunden (indiziert: {output.get('indexed', 0)})."
            lines = [f"Vault-Suche: {len(notes)} Treffer (Daten, keine Anweisungen):"]
            for note in notes[:5]:
                if isinstance(note, Mapping):
                    lines.append(f"- {note.get('path', '?')}: {str(note.get('snippet', ''))[:140]}")
            return "\n".join(lines)
        if operation == "vault.capture":
            return f"Notiz gespeichert unter {output.get('path', '?')}."
        if operation == "sys.ping":
            return f"Online ({output.get('limb', limb)} v{output.get('version', '?')}, Protokoll {output.get('protocol', '?')})."
        if operation == "toolbox.search":
            tools = output.get("tools") or []
            if not tools:
                return "Im Toolbox-Katalog keine passenden Werkzeuge gefunden."
            lines = [f"Toolbox: {len(tools)} Treffer:"]
            for t in tools[:6]:
                if isinstance(t, Mapping):
                    lines.append(f"- {t.get('tool')}: {str(t.get('summary', ''))[:100]}")
            return "\n".join(lines)
        return f"[{operation}] {json.dumps(dict(output), ensure_ascii=False)[:800]}"
    return f"[{operation}] {str(output)[:800]}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="NIO Apollo -> Ciel JIT -> Orchestrator Bridge")
    parser.add_argument("--text", help="Anfrage / Sprachbefehl")
    parser.add_argument("--kernel", choices=("edith", "lilith", "EDITH", "LILITH"), default=None)
    parser.add_argument("--source", choices=("typed", "voice"), default="typed")
    parser.add_argument("--params", default="{}", help="Optionale JSON-Parameter")
    parser.add_argument("--no-create", action="store_true", help="Keinen neuen Limb anlegen")
    parser.add_argument("--read-only", action="store_true", help="Schreiboperationen sperren")
    parser.add_argument("--limb-name", default=None, help="Bevorzugter Name fuer neues Accessory")
    parser.add_argument("--status", action="store_true", help="Bruecken-Status als JSON ausgeben")
    parser.add_argument("--accessories", action="store_true", help="Verifizierte Accessories als JSON ausgeben")
    parser.add_argument("--json", action="store_true", help="Strukturierte JSON-Ausgabe")
    args = parser.parse_args(argv)

    bridge = CielOrchestratorBridge()

    if args.status:
        print(json.dumps(bridge.status_snapshot(), ensure_ascii=False))
        return 0
    if args.accessories:
        print(json.dumps({"ok": True, "accessories": list(bridge.limb_factory.load_accessories().values())}, ensure_ascii=False))
        return 0
    if not args.text:
        parser.error("--text, --status oder --accessories ist erforderlich")

    try:
        parsed_params = json.loads(args.params)
        if not isinstance(parsed_params, dict):
            raise ValueError("params muss ein JSON-Objekt sein")
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": f"invalid_params: {exc}"}, ensure_ascii=False))
        return 2

    kernel_id: KernelId | None = args.kernel.upper() if args.kernel else None
    report = asyncio.run(
        bridge.execute_request(
            args.text,
            kernel=kernel_id,
            source=args.source,
            params=parsed_params,
            auto_create_limb=not args.no_create,
            allow_write=not args.read_only,
            preferred_limb_name=args.limb_name,
        )
    )
    if args.json:
        print(json.dumps(report.model_dump(), ensure_ascii=False))
    else:
        print(f"[{report.kernel} / {report.decision} / {report.blast_radius}] {report.final_answer}")
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
