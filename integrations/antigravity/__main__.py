"""CLI: ``python3 -m integrations.antigravity {tools,ask,serve}`` (vom Repo-Root aus)."""

from __future__ import annotations

import argparse
import json
import os
import sys

from .catalog import PRIVATE_OPS, Catalog
from .client import AntigravityError, ask, http_transport
from .mcp_server import make_server


def main() -> int:
    parser = argparse.ArgumentParser(prog="python3 -m integrations.antigravity", description="NIO und Ciel fuer den Antigravity-Agenten")
    parser.add_argument("--allow-private", action="append", default=[], metavar="OP", help=f"zusaetzlich freigeben: {', '.join(sorted(PRIVATE_OPS))}")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("tools", help="freigegebene Werkzeuge anzeigen")
    ask_cmd = sub.add_parser("ask", help="Aufgabe an Antigravity geben (braucht GEMINI_API_KEY)")
    ask_cmd.add_argument("prompt")
    ask_cmd.add_argument("--mcp-url", default="", help="oeffentliche https-Adresse des NIO-MCP-Servers statt Function-Modus")
    serve_cmd = sub.add_parser("serve", help="MCP-Server auf 127.0.0.1 starten (braucht NIO_MCP_TOKEN)")
    serve_cmd.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    token = os.environ.get("NIO_MCP_TOKEN", "")
    try:
        catalog = Catalog(private_ops=args.allow_private)
        if args.command == "tools":
            print(json.dumps(catalog.tools(), ensure_ascii=False, indent=2))
        elif args.command == "serve":
            with make_server(catalog, token, port=args.port) as server:
                print(f"NIO-MCP-Server: http://127.0.0.1:{args.port}/mcp", file=sys.stderr)
                server.serve_forever()
        else:
            key = os.environ.get("GEMINI_API_KEY", "")
            if not key:
                raise ValueError("GEMINI_API_KEY fehlt")
            if args.mcp_url and not token:
                raise ValueError("NIO_MCP_TOKEN fehlt")
            print(ask(args.prompt, catalog, http_transport(key), mcp_url=args.mcp_url, mcp_token=token))
    except KeyboardInterrupt:
        return 0
    except (AntigravityError, ValueError, OSError) as exc:
        print(f"Fehler: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
