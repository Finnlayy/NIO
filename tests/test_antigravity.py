"""Antigravity-Anbindung: Katalog, MCP-Server (echtes HTTP lokal) und Client (Fake-API)."""

from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from integrations.antigravity.catalog import PRIVATE_OPS, Catalog, ToolError, run_operation
from integrations.antigravity.client import AGENT, API, AntigravityError, ask
from integrations.antigravity.mcp_server import MODERN, make_server

TOKEN = "t" * 32
META = {"io.modelcontextprotocol/protocolVersion": MODERN, "io.modelcontextprotocol/clientCapabilities": {}}


def fake_runner(limb, op, params):
    if params.get("message") == "kaputt":
        raise ToolError("absichtlich")
    return {"limb": limb, "op": op, "params": params}


class CatalogTest(unittest.TestCase):
    def setUp(self):
        self.catalog = Catalog(runner=fake_runner)
        self.names = {t["name"] for t in self.catalog.tools()}

    def test_only_read_only_tools_and_private_needs_opt_in(self):
        self.assertLessEqual({"nio_agents", "ciel_find_tools", "sys_echo", "toolbox_search"}, self.names)
        for op in (*PRIVATE_OPS, "shell.exec", "fs.delete", "fs.write"):
            self.assertNotIn(op.replace(".", "_"), self.names)
        opened = Catalog(private_ops=["vault.search"], runner=fake_runner)
        self.assertIn("vault_search", {t["name"] for t in opened.tools()})
        with self.assertRaises(ValueError):
            Catalog(private_ops=["shell.exec"])

    def test_unknown_tool_and_bad_arguments_fail_closed(self):
        for name, args in (("shell_exec", {}), ("vault_search", {"query": "x"}), ("sys_echo", []), ("ciel_find_tools", {})):
            with self.assertRaises(ToolError):
                self.catalog.call(name, args)

    def test_agents_and_ciel(self):
        agents = {a["name"]: a for a in self.catalog.call("nio_agents", {})["agents"]}
        self.assertLessEqual({"ciel", "rea", "toolbox", "trading"}, set(agents))
        self.assertEqual(agents["rea"]["tools"], [])
        hits = self.catalog.call("ciel_find_tools", {"intent": "Werkzeuge im Katalog finden"})["tools"]
        self.assertEqual(hits[0]["name"], "toolbox_search")

    def test_schema_marks_required(self):
        describe = next(t for t in self.catalog.tools() if t["name"] == "toolbox_describe")
        self.assertEqual(describe["parameters"]["required"], ["tool"])
        self.assertEqual(describe["parameters"]["properties"]["tool"]["type"], "string")

    def test_real_jobs_roundtrip_in_parallel_and_errors(self):
        with tempfile.TemporaryDirectory() as tmp:

            def search(_i):
                return run_operation("toolbox", "toolbox.search", {"query": "vault"}, runtime_dir=Path(tmp))

            # "dev" erlaubt nur einen Job gleichzeitig; parallele Aufrufe duerfen trotzdem nicht scheitern.
            with ThreadPoolExecutor(3) as pool:
                self.assertTrue(all(isinstance(r, dict) for r in pool.map(search, range(3))))
            with self.assertRaisesRegex(ToolError, "echo"):
                run_operation("echo", "toolbox.search", {}, runtime_dir=Path(tmp))


class McpServerTest(unittest.TestCase):
    def setUp(self):
        self.server = make_server(Catalog(runner=fake_runner), TOKEN, port=0)
        self.server.RequestHandlerClass.log_message = lambda *a: None
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def post(self, body, headers=None, *, token=TOKEN, method="POST"):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        try:
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            conn.request(method, "/mcp", raw, {"Authorization": f"Bearer {token}", **(headers or {})})
            response = conn.getresponse()
            data = response.read()
            return response.status, json.loads(data) if data else None
        finally:
            conn.close()

    def modern(self, method, **params):
        headers = {"MCP-Protocol-Version": MODERN, "Mcp-Method": method}
        if "name" in params:
            headers["Mcp-Name"] = params["name"]
        return self.post({"jsonrpc": "2.0", "id": 1, "method": method, "params": {**params, "_meta": META}}, headers)

    def test_rejects_without_token_and_from_browser(self):
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        self.assertEqual(self.post(ping, token="falsch")[0], 401)
        self.assertEqual(self.post(ping, {"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.post(b"", method="GET")[0], 405)
        for bad in ("", "kurz"):
            with self.assertRaises(ValueError):
                make_server(Catalog(runner=fake_runner), bad, port=0)

    def test_legacy_client(self):
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
        self.assertEqual(self.post(init)[1]["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(self.post({"jsonrpc": "2.0", "method": "notifications/initialized"}), (202, None))
        call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "sys_echo", "arguments": {"message": "hi"}}}
        result = self.post(call, {"MCP-Protocol-Version": "2025-06-18"})[1]["result"]
        self.assertFalse(result["isError"])
        self.assertEqual(json.loads(result["content"][0]["text"])["op"], "sys.echo")

    def test_modern_client(self):
        self.assertIn(MODERN, self.modern("server/discover")[1]["result"]["supportedVersions"])
        listed = self.modern("tools/list")[1]["result"]
        self.assertEqual(listed["resultType"], "complete")
        self.assertIn("inputSchema", listed["tools"][0])
        self.assertTrue(self.modern("tools/call", name="sys_echo", arguments={"message": "kaputt"})[1]["result"]["isError"])

    def test_protocol_errors(self):
        self.assertEqual(self.post(b"{")[1]["error"]["code"], -32700)
        self.assertEqual(self.post([])[1]["error"]["code"], -32600)
        self.assertEqual(self.modern("tools/call", name="shell_exec")[1]["error"]["code"], -32602)
        self.assertEqual(self.modern("gibts/nicht")[0], 404)
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"_meta": META}}
        self.assertEqual(self.post(body, {"MCP-Protocol-Version": MODERN})[1]["error"]["code"], -32020)
        self.assertEqual(self.post(body | {"params": {}}, {"MCP-Protocol-Version": "1900-01-01"})[1]["error"]["code"], -32022)


DONE = {"id": "i2", "status": "completed", "steps": [{"type": "model_output", "content": [{"type": "text", "text": "fertig"}]}]}


class ClientTest(unittest.TestCase):
    def setUp(self):
        self.catalog = Catalog(runner=fake_runner)
        self.sent = []

    def api(self, *responses):
        queue = list(responses)

        def send(method, url, body):
            self.sent.append((method, url, body))
            return queue.pop(0)

        return send

    def ask(self, send, **kwargs):
        return ask("Hallo", self.catalog, send, sleep=lambda _s: None, **kwargs)

    def test_function_mode_runs_only_own_pending_calls(self):
        steps = [
            {"type": "function_call", "id": "c0", "name": "write_file", "arguments": {}},
            {"type": "function_call", "id": "c1", "name": "sys_echo", "arguments": {"message": "hi"}},
            {"type": "function_call", "id": "c2", "name": "sys_echo", "arguments": {"message": "kaputt"}},
        ]
        send = self.api(
            {"id": "i1", "status": "in_progress"},
            {"id": "i1", "status": "requires_action", "environment_id": "env1", "steps": steps},
            DONE,
        )
        self.assertEqual(self.ask(send), "fertig")
        self.assertEqual(self.sent[0][2]["agent"], AGENT)
        self.assertEqual(self.sent[1][:2], ("GET", f"{API}/i1"))
        follow_up = self.sent[2][2]
        self.assertEqual((follow_up["previous_interaction_id"], follow_up["environment"]), ("i1", "env1"))
        self.assertEqual([r["call_id"] for r in follow_up["input"]], ["c1", "c2"])
        self.assertEqual(follow_up["input"][1]["result"], {"error": "absichtlich"})

    def test_mcp_mode_request(self):
        self.assertEqual(self.ask(self.api(DONE), mcp_url="https://nio.example/mcp", mcp_token=TOKEN), "fertig")
        (tool,) = self.sent[0][2]["tools"]
        self.assertEqual((tool["type"], tool["name"], tool["headers"]["Authorization"]), ("mcp_server", "nio", f"Bearer {TOKEN}"))
        self.assertIn("ciel_find_tools", tool["allowed_tools"])
        with self.assertRaises(ValueError):
            self.ask(self.api(), mcp_url="http://nio.example/mcp", mcp_token=TOKEN)

    def test_failure_and_timeout(self):
        with self.assertRaises(AntigravityError):
            self.ask(self.api({"id": "i1", "status": "failed"}))
        with self.assertRaises(AntigravityError):
            self.ask(self.api({"id": "i1", "status": "in_progress"}, {}), timeout_s=-1)
        self.assertEqual(self.sent[-1][:2], ("POST", f"{API}/i1:cancel"))


if __name__ == "__main__":
    unittest.main()
