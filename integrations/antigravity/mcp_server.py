"""NIO als MCP-Server (Streamable HTTP, zustandslos, nur Werkzeuge).

Bedient die aktuelle Revision 2026-07-28 (``server/discover``, Metadaten je
Anfrage) und aeltere Clients mit ``initialize``-Handshake. Jede Anfrage braucht
das Bearer-Token; gebunden wird an 127.0.0.1, die Veroeffentlichung uebernimmt
ein HTTPS-Tunnel.
"""

from __future__ import annotations

import hmac
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import BoundedSemaphore
from typing import Any

from .catalog import Catalog, ToolError

MODERN = "2026-07-28"
LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26")
SERVER_INFO = {"name": "nio", "version": "0.1.0"}
MIN_TOKEN_CHARS = 32
MAX_BODY = 1_000_000
MAX_PARALLEL = 4
_META = "io.modelcontextprotocol/"


class RpcError(Exception):
    def __init__(self, code: int, message: str, *, http: int = 200, data: Any = None) -> None:
        super().__init__(message)
        self.code, self.http, self.data = code, http, data


def _check_modern(message: dict[str, Any], headers: Any) -> bool:
    """True bei Revision 2026-07-28; wirft bei widerspruechlichen Angaben."""
    params = message.get("params") or {}
    meta = params.get("_meta") or {}
    if not isinstance(meta, dict):
        raise RpcError(-32602, "_meta muss ein Objekt sein", http=400)
    header, declared = headers.get("MCP-Protocol-Version"), meta.get(_META + "protocolVersion")
    if declared is None and header != MODERN:
        if header and header not in LEGACY:
            raise RpcError(-32022, "Unsupported protocol version", http=400, data={"supported": [MODERN, *LEGACY], "requested": header})
        return False
    if declared is None or not isinstance(meta.get(_META + "clientCapabilities"), dict):
        raise RpcError(-32602, "protocolVersion und clientCapabilities in _meta sind Pflicht", http=400)
    if header != declared or headers.get("Mcp-Method") != message.get("method"):
        raise RpcError(-32020, "Header passen nicht zur Anfrage", http=400)
    if message.get("method") == "tools/call" and headers.get("Mcp-Name") != params.get("name"):
        raise RpcError(-32020, "Mcp-Name passt nicht zur Anfrage", http=400)
    if declared != MODERN:
        raise RpcError(-32022, "Unsupported protocol version", http=400, data={"supported": [MODERN, *LEGACY], "requested": declared})
    return True


def handle(catalog: Catalog, message: dict[str, Any], headers: Any) -> dict[str, Any]:
    """Beantwortet eine JSON-RPC-Anfrage (ohne Transport) mit dem ``result``."""
    method, params = message.get("method"), message.get("params") or {}
    if not isinstance(params, dict):
        raise RpcError(-32602, "params muss ein Objekt sein", http=400)
    modern = _check_modern(message, headers)
    cache = {"ttlMs": 60_000, "cacheScope": "private"} if modern else {}
    if method == "initialize" and not modern:
        wanted = params.get("protocolVersion")
        version = wanted if wanted in LEGACY else LEGACY[0]
        return {"protocolVersion": version, "capabilities": {"tools": {}}, "serverInfo": SERVER_INFO}
    if method == "ping" and not modern:
        return {}
    if method == "server/discover" and modern:
        result: dict[str, Any] = {"supportedVersions": [MODERN, *LEGACY], "capabilities": {"tools": {}}, **cache}
    elif method == "tools/list":
        tools = [{"name": t["name"], "description": t["description"], "inputSchema": t["parameters"]} for t in catalog.tools()]
        result = {"tools": tools, **cache}
    elif method == "tools/call":
        name = params.get("name")
        if name not in {t["name"] for t in catalog.tools()}:
            raise RpcError(-32602, f"Unbekanntes Werkzeug: {name}")
        try:
            text, failed = json.dumps(catalog.call(name, params.get("arguments") or {}), ensure_ascii=False), False
        except ToolError as exc:
            text, failed = str(exc), True
        result = {"content": [{"type": "text", "text": text}], "isError": failed}
    else:
        raise RpcError(-32601, f"Methode nicht gefunden: {method}", http=404 if modern else 200)
    if modern:
        result |= {"resultType": "complete", "_meta": {_META + "serverInfo": SERVER_INFO}}
    return result


def make_server(catalog: Catalog, token: str, *, port: int = 8765) -> ThreadingHTTPServer:
    """Baut den Server auf 127.0.0.1; ohne ausreichend langes Token startet er nicht."""
    if len(token) < MIN_TOKEN_CHARS or not token.isascii():
        raise ValueError(f"NIO_MCP_TOKEN fehlt oder ist zu kurz (mindestens {MIN_TOKEN_CHARS} ASCII-Zeichen)")
    expected = f"Bearer {token}".encode()
    slots = BoundedSemaphore(MAX_PARALLEL)

    class Handler(BaseHTTPRequestHandler):
        timeout = 30

        def _reply(self, status: int, body: dict[str, Any] | None = None) -> None:
            raw = b"" if body is None else json.dumps(body, ensure_ascii=False).encode()
            self.send_response(status)
            if raw:
                self.send_header("Content-Type", "application/json")
            if status == 401:
                self.send_header("WWW-Authenticate", "Bearer")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _admit(self) -> bool:
            given = self.headers.get("Authorization", "").encode("utf-8", "replace")
            if self.headers.get("Origin"):  # Browser haben hier nichts zu suchen (DNS-Rebinding).
                self._reply(403)
            elif not hmac.compare_digest(given, expected):
                self._reply(401)
            elif self.path != "/mcp":
                self._reply(404)
            else:
                return True
            return False

        def do_GET(self) -> None:
            if self._admit():
                self._reply(405)

        do_DELETE = do_GET

        def do_POST(self) -> None:
            if not self._admit():
                return
            length = self.headers.get("Content-Length", "")
            if not length.isdecimal():
                self._reply(411)
                return
            if int(length) > MAX_BODY:
                self._reply(413)
                return
            msg_id: Any = None
            status = 200
            try:
                try:
                    message = json.loads(self.rfile.read(int(length)))
                except ValueError as exc:
                    raise RpcError(-32700, "Ungueltiges JSON", http=400) from exc
                if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
                    raise RpcError(-32600, "Ungueltige JSON-RPC-Anfrage", http=400)
                if "id" not in message:
                    self._reply(202)
                    return
                msg_id = message["id"]
                with slots:
                    body: dict[str, Any] = {"result": handle(catalog, message, self.headers)}
            except RpcError as exc:
                error = {"code": exc.code, "message": str(exc), **({"data": exc.data} if exc.data is not None else {})}
                body, status = {"error": error}, exc.http
            except Exception as exc:
                self.log_error("Interner Fehler: %r", exc)
                body, status = {"error": {"code": -32603, "message": "Interner Fehler"}}, 500
            self._reply(status, {"jsonrpc": "2.0", "id": msg_id, **body})

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)
