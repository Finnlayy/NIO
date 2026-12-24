"""Startet den Antigravity-Agenten (Gemini Interactions API) mit NIO-Werkzeugen.

Zwei Wege:

* **Function-Modus** (Standard): Antigravity fordert Werkzeuge an, NIO fuehrt sie
  lokal aus und schickt nur das Ergebnis. Kein offener Port noetig.
* **MCP-Modus** (``mcp_url``): Google ruft den NIO-MCP-Server direkt auf; die
  Adresse muss per HTTPS aus dem Internet erreichbar sein.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from .catalog import Catalog, ToolError

API = "https://generativelanguage.googleapis.com/v1beta/interactions"
AGENT = "antigravity-preview-09-2026"
POLL_S = 5.0

Transport = Callable[[str, str, dict[str, Any] | None], dict[str, Any]]


class AntigravityError(Exception):
    """API-Fehler oder Lauf ohne verwertbares Ende."""


def http_transport(api_key: str) -> Transport:
    """HTTP-Transport; der Schluessel steht nur im Header, nie in URL oder Meldung."""

    def send(method: str, url: str, body: dict[str, Any] | None) -> dict[str, Any]:
        request = urllib.request.Request(
            url,
            method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return dict(json.load(response))
        except urllib.error.HTTPError as exc:
            with exc:
                detail = exc.read(2000).decode("utf-8", "replace")
            raise AntigravityError(f"HTTP {exc.code}: {detail}") from exc
        except (OSError, ValueError) as exc:
            raise AntigravityError(f"Gemini-API nicht erreichbar oder Antwort unlesbar: {exc}") from exc

    return send


def mcp_tools(catalog: Catalog, url: str, token: str) -> list[dict[str, Any]]:
    """Baut den ``mcp_server``-Eintrag fuer den Request."""
    if urllib.parse.urlsplit(url).scheme != "https":
        raise ValueError("Die MCP-Adresse muss mit https:// beginnen, sonst ginge das Token im Klartext raus")
    names = [tool["name"] for tool in catalog.tools()]
    return [{"type": "mcp_server", "name": "nio", "url": url, "headers": {"Authorization": f"Bearer {token}"}, "allowed_tools": names}]


def _output_text(interaction: dict[str, Any]) -> str:
    parts = [p for s in interaction.get("steps") or [] if s.get("type") == "model_output" for p in s.get("content") or []]
    return "".join(p.get("text", "") for p in parts if p.get("type") == "text")


def ask(
    prompt: str,
    catalog: Catalog,
    send: Transport,
    *,
    mcp_url: str = "",
    mcp_token: str = "",
    max_rounds: int = 10,
    timeout_s: float = 900.0,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """Stellt eine Aufgabe und liefert den Antworttext."""
    functions = [{"type": "function", **tool} for tool in catalog.tools()]
    names = {tool["name"] for tool in functions}
    tools = mcp_tools(catalog, mcp_url, mcp_token) if mcp_url else functions
    body: dict[str, Any] = {"agent": AGENT, "input": prompt, "environment": "remote", "tools": tools, "background": True}
    deadline = time.monotonic() + timeout_s
    for _ in range(max_rounds):
        current = send("POST", API, body)
        interaction_id = str(current.get("id") or "")
        if not interaction_id:
            raise AntigravityError("Antwort ohne Interaktions-ID")
        url = f"{API}/{urllib.parse.quote(interaction_id, safe='')}"
        while current.get("status") == "in_progress":
            if time.monotonic() > deadline:
                send("POST", f"{url}:cancel", None)
                raise AntigravityError(f"Zeitlimit von {timeout_s:.0f} s erreicht, Lauf abgebrochen")
            sleep(POLL_S)
            current = send("GET", url, None)
        status = current.get("status")
        if status == "completed":
            return _output_text(current)
        if status != "requires_action":
            raise AntigravityError(f"Lauf endete mit Status {status!r}: {_output_text(current)[:500]}")
        steps = current.get("steps") or []
        answered = {s.get("call_id") for s in steps if s.get("type") == "function_result"}
        # Dateisystem-Aufrufe erscheinen auch hier, die erledigt aber Googles Sandbox selbst.
        pending = [s for s in steps if s.get("type") == "function_call" and s.get("id") not in answered and s.get("name") in names]
        if not pending or mcp_url:
            raise AntigravityError("Antigravity wartet auf eine Aktion, die NIO nicht kennt")
        results = []
        for step in pending:
            try:
                result = catalog.call(step["name"], step.get("arguments") or {})
            except ToolError as exc:
                result = {"error": str(exc)}
            results.append({"type": "function_result", "name": step["name"], "call_id": step["id"], "result": result})
        body = {**body, "input": results, "previous_interaction_id": interaction_id}
        if current.get("environment_id"):
            body["environment"] = current["environment_id"]
    raise AntigravityError(f"Nach {max_rounds} Runden kein Ergebnis")
