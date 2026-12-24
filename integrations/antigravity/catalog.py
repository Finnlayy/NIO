"""Werkzeugkatalog: NIO-Agenten und Ciel fuer den Antigravity-Agenten.

Gemeinsame Grundlage fuer beide Wege (MCP-Server und lokaler Function-Modus).
Welche Operationen ueberhaupt in Frage kommen, entscheidet allein die
Read-only-Freigabe des ASTRA-Adapters; ausgefuehrt wird ueber die NIO-CLI,
damit Timer, Rechtepruefung und Archiv unveraendert gelten.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from apollo.ciel.registry import ColdStorageRegistry
from integrations.astra.nio_adapter import allowed, registry

ROOT = Path(__file__).resolve().parents[2]

#: Liefern private Inhalte (Notizen, Handelsdaten) an Google: nur mit ausdruecklicher Freigabe.
PRIVATE_OPS = frozenset({"vault.search", "trading.status", "trading.lake_summary"})

MAX_RESULT_CHARS = 16_000
JOB_DEADLINE_S = 30
#: Das Profil "dev" erlaubt nur einen Job gleichzeitig: Aufrufe laufen nacheinander.
_JOB_LOCK = threading.Lock()
_JSON_TYPES = {"int": "integer", "bool": "boolean", "float": "number", "string": "string"}

Runner = Callable[[str, str, dict[str, Any]], dict[str, Any]]


class ToolError(Exception):
    """Werkzeug unbekannt, nicht freigegeben oder fehlgeschlagen."""


def _schema(params: dict[str, Any]) -> dict[str, Any]:
    """Uebersetzt die Kurzform aus operations.json (``"string (pflicht, ..)"``) in JSON-Schema."""
    properties: dict[str, Any] = {}
    required: list[str] = []
    for name, spec in params.items():
        text = str(spec)
        words = text.split()
        kind = _JSON_TYPES.get(words[0]) if words else None
        properties[name] = {"description": text, **({"type": kind} if kind else {})}
        if "(pflicht" in text:
            required.append(name)
    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


def run_operation(limb: str, op: str, params: dict[str, Any], *, root: Path = ROOT, runtime_dir: Path | None = None) -> dict[str, Any]:
    """Fuehrt eine Operation als regulaeren NIO-Job aus und liefert deren ``output``."""
    cmd = [sys.executable, "-m", "orchestrator", "--json", "--quiet"]
    cmd += ["--runtime-dir", str(runtime_dir)] if runtime_dir else []
    cmd += ["job", "run", "--limb", limb, "--op", op, "--goal", f"Antigravity: {op}", "--deadline", str(JOB_DEADLINE_S)]
    cmd.append("--params=" + json.dumps(params, ensure_ascii=False))
    try:
        with _JOB_LOCK:
            proc = subprocess.run(cmd, cwd=root, text=True, capture_output=True, timeout=JOB_DEADLINE_S * 3, check=False)
    except subprocess.TimeoutExpired as exc:
        raise ToolError(f"{op}: Zeitlimit ueberschritten") from exc
    try:
        report = json.loads(proc.stdout)
        if report.get("ok") is False:  # NIO hat den Job gar nicht erst angenommen.
            raise ToolError(f"{op}: {report['error']['message']}")
        attempt = report["attempts"][-1]
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise ToolError(f"{op}: kein auswertbares Ergebnis (Exit {proc.returncode}): {proc.stdout[-300:].strip()}") from exc
    if proc.returncode != 0 or attempt.get("status") != "success":
        raise ToolError(f"{op}: {json.dumps(attempt.get('error') or attempt.get('status'), ensure_ascii=False)}")
    return dict(attempt.get("output") or {})


class Catalog:
    """Freigegebene Werkzeuge; unbekannte Namen werden immer abgewiesen."""

    def __init__(self, *, private_ops: Iterable[str] = (), root: Path = ROOT, runner: Runner | None = None) -> None:
        extra = set(private_ops)
        if unknown := extra - PRIVATE_OPS:
            raise ValueError(f"Nicht freigebbar: {', '.join(sorted(unknown))}. Moeglich: {', '.join(sorted(PRIVATE_OPS))}")
        self._runner: Runner = runner or (lambda limb, op, params: run_operation(limb, op, params, root=root))
        _, self._limbs = registry(root)
        self._ops: dict[str, tuple[str, str, dict[str, Any]]] = {}
        self._ciel = ColdStorageRegistry()
        for op, spec in allowed(root).items():
            if op in PRIVATE_OPS and op not in extra:
                continue
            limb = next(n for n in spec["implemented_by"] if self._limbs.get(n, {}).get("status") == "active" and op in self._limbs[n]["operations"])
            name = op.replace(".", "_")
            self._ops[name] = (limb, op, spec)
            self._ciel.register(
                {"name": name, "description": spec["description"], "parameters": _schema(spec.get("params") or {}), "meta": {"limb": limb}},
                origin="limb",
                persist=False,
            )

    def tools(self) -> list[dict[str, Any]]:
        """Werkzeuge in neutraler Form (``name``/``description``/``parameters``)."""
        own = [
            {
                "name": "nio_agents",
                "description": "Listet Ciel und alle NIO-Agenten (Limbs) mit Status und den hier aufrufbaren Werkzeugen.",
                "parameters": {"type": "object", "properties": {}},
            },
            {
                "name": "ciel_find_tools",
                "description": "Ciel waehlt zu einer Absicht die passendsten freigegebenen NIO-Werkzeuge samt Schema aus.",
                "parameters": {
                    "type": "object",
                    "properties": {"intent": {"type": "string", "description": "Was erreicht werden soll"}},
                    "required": ["intent"],
                },
            },
        ]
        return own + self._ciel.to_prompt_schemas(self._ops)

    def call(self, name: str, arguments: Any) -> dict[str, Any]:
        """Fuehrt ein Werkzeug aus; jeder Fehler kommt als :class:`ToolError`."""
        if not isinstance(arguments, dict):
            raise ToolError("Argumente muessen ein JSON-Objekt sein")
        if name == "nio_agents":
            return self._agents()
        if name == "ciel_find_tools":
            intent = arguments.get("intent")
            if not isinstance(intent, str) or not intent.strip():
                raise ToolError("'intent' fehlt")
            hits = self._ciel.search(intent, top_k=3)
            return {"tools": [{**self._ciel.to_prompt_schemas([h.name])[0], "score": round(h.score, 3)} for h in hits]}
        if name not in self._ops:
            raise ToolError(f"Werkzeug {name!r} ist nicht freigegeben")
        limb, op, _ = self._ops[name]
        output = self._runner(limb, op, arguments)
        text = json.dumps(output, ensure_ascii=False)
        if len(text) > MAX_RESULT_CHARS:
            return {"truncated": True, "text": text[:MAX_RESULT_CHARS]}
        return output

    def _agents(self) -> dict[str, Any]:
        agents = [{"name": "ciel", "status": "active", "description": "Werkzeugauswahl (JIT)", "tools": ["ciel_find_tools"]}]
        for limb, spec in self._limbs.items():
            tools = [name for name, (owner, _, _) in self._ops.items() if owner == limb]
            agents.append({"name": limb, "status": spec.get("status"), "description": spec.get("description", ""), "tools": tools})
        return {"agents": agents}
