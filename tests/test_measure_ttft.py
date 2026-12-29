"""TTFT-Messung gegen einen lokalen Streaming-Server, kein Beleg fuer echte Provider."""
from __future__ import annotations

import contextlib
import io
import json
import os
import threading
import time
import unittest
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from scripts import measure_ttft

KEY = "ttft-fixture-credential"


@contextlib.contextmanager
def _server(status: int = 200, delay_s: float = 0.0, content: bool = True) -> Iterator[tuple[str, list[dict]]]:
    requests: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            pass

        def do_POST(self) -> None:
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(status)
            self.end_headers()
            if status != 200:
                return
            with contextlib.suppress(OSError):
                self.wfile.write(b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n')
                self.wfile.flush()
                time.sleep(delay_s)
                if content:
                    self.wfile.write(b'data: {"choices":[{"delta":{"content":"OK"}}]}\n\n')
                self.wfile.write(b"data: [DONE]\n\n")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"127.0.0.1:{server.server_port}", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class MeasureTTFTTests(unittest.TestCase):
    def run_main(self, env: dict[str, str], *argv: str) -> tuple[int, dict, str]:
        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out):
            code = measure_ttft.main([*argv, "--pause", "0"])
        return code, json.loads(out.getvalue()), out.getvalue()

    def gateway_env(self, host: str) -> dict[str, str]:
        return {"FREELLMAPI_KEY": KEY, "FREELLMAPI_MODEL": "fixture", "FREELLMAPI_HOST": host}

    def test_ttft_waits_for_visible_text_and_report_is_secret_free(self) -> None:
        with _server(delay_s=0.1) as (host, requests):
            code, report, raw = self.run_main(self.gateway_env(host), "--provider", "freellm", "--runs", "3")
        self.assertEqual(code, 0)
        self.assertEqual(len(requests), 3)
        self.assertTrue(all(r["stream"] is True and r["max_tokens"] == 256 for r in requests))
        result = report["providers"]["freellm"]
        self.assertEqual((result["ok"], result["errorRate"]), (3, 0.0))
        self.assertGreaterEqual(result["ttftMs"]["median"], 95)
        self.assertNotIn(KEY, raw)

    def test_failures_are_counted_not_timed(self) -> None:
        for status, expected in ((402, "credits_exhausted"), (429, "rate_limited"), (500, "upstream_error")):
            with self.subTest(status=status), _server(status=status) as (host, _requests):
                code, report, _raw = self.run_main(self.gateway_env(host), "--provider", "freellm", "--runs", "2")
                self.assertEqual(code, 2)
                self.assertEqual(report["providers"]["freellm"]["errors"], {expected: 2})
                self.assertIsNone(report["providers"]["freellm"]["ttftMs"])

    def test_timeout_and_empty_answer(self) -> None:
        with _server(delay_s=0.5) as (host, _requests):
            _code, report, _raw = self.run_main(self.gateway_env(host), "--provider", "freellm", "--runs", "1", "--timeout", "0.1")
        self.assertEqual(report["providers"]["freellm"]["errors"], {"timeout": 1})
        with _server(content=False) as (host, _requests):
            _code, report, _raw = self.run_main(self.gateway_env(host), "--provider", "freellm", "--runs", "1")
        self.assertEqual(report["providers"]["freellm"]["errors"], {"invalid_response": 1})

    def test_unconfigured_providers_send_nothing(self) -> None:
        with mock.patch.object(measure_ttft, "measure_once") as request:
            code, report, _raw = self.run_main({"ARENA_API_KEY": KEY}, "--provider", "arena", "--provider", "groq", "--provider", "nope")
        request.assert_not_called()
        self.assertEqual(code, 2)
        self.assertEqual({k: v["error"] for k, v in report["providers"].items()},
                         {"arena": "model_missing", "groq": "missing_secret", "nope": "unknown_provider"})

    def test_p95_is_a_measured_value(self) -> None:
        samples = [{"ttft_ms": float(n), "total_ms": float(n)} for n in range(1, 21)]
        self.assertEqual(measure_ttft.summarize(samples)["ttftMs"], {"median": 10.5, "p95": 19.0, "max": 20.0})


if __name__ == "__main__":
    unittest.main()
