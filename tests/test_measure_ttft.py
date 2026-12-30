"""TTFT-Messung mit gefaelschtem Opener und gefaelschter Uhr: kein Netz, kein Beleg fuer echte Provider."""
from __future__ import annotations

import contextlib
import email.message
import http.client
import io
import json
import os
import unittest
import urllib.error
from collections.abc import Iterator
from typing import Any
from unittest import mock

from scripts import measure_ttft

KEY = "ttft-fixture-credential"
ROLE = b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n'
TEXT = b'data: {"choices":[{"delta":{"content":"OK"},"finish_reason":null}]}\n'
STOP = b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n'
DONE = b"data: [DONE]\n"


class FakeTransport:
    """Ersetzt Opener und Uhr. ``stream`` besteht aus Zeilen, Wartezeiten (float) und Fehlern."""

    def __init__(self, *stream: bytes | float | Exception, status: int = 200) -> None:
        self.stream, self.status, self.now = stream, status, 100.0
        self.requests: list[Any] = []

    def perf_counter(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def open(self, request: Any, timeout: float) -> Any:
        self.requests.append(request)
        if self.status != 200:
            raise urllib.error.HTTPError(request.full_url, self.status, "", email.message.Message(), io.BytesIO())
        return contextlib.nullcontext(self._lines())

    def _lines(self) -> Iterator[bytes]:
        for part in self.stream:
            if isinstance(part, float):
                self.now += part
            elif isinstance(part, Exception):
                raise part
            else:
                yield part


class MeasureTTFTTests(unittest.TestCase):
    def run_main(self, env: dict[str, str], *argv: str) -> tuple[int, dict, str]:
        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out):
            code = measure_ttft.main([*argv, "--pause", "0"])
        return code, json.loads(out.getvalue()), out.getvalue()

    def measure(self, transport: FakeTransport, *argv: str) -> tuple[int, dict, str]:
        with mock.patch.object(measure_ttft.urllib.request, "build_opener", return_value=transport), \
                mock.patch.object(measure_ttft, "time", transport):
            code, report, raw = self.run_main({"FREELLMAPI_KEY": KEY, "FREELLMAPI_MODEL": "fixture"}, "--provider", "freellm", *argv)
        return code, report["providers"]["freellm"], raw

    def test_ttft_waits_for_visible_text_and_report_is_secret_free(self) -> None:
        transport = FakeTransport(0.2, ROLE, 0.3, TEXT, 0.5, STOP, DONE)
        code, result, raw = self.measure(transport, "--runs", "3")
        self.assertEqual(code, 0)
        bodies = [json.loads(r.data) for r in transport.requests]
        self.assertEqual(len(bodies), 3)
        self.assertTrue(all(b["stream"] is True and b["max_tokens"] == 256 for b in bodies))
        self.assertEqual((result["ok"], result["errorRate"]), (3, 0.0))
        self.assertEqual((result["ttftMs"]["median"], result["totalMs"]["median"]), (500.0, 1000.0))
        self.assertNotIn(KEY, raw)

    def test_failures_are_counted_not_timed(self) -> None:
        for status, expected in ((401, "auth_failed"), (402, "credits_exhausted"), (429, "rate_limited"), (500, "upstream_error")):
            with self.subTest(status=status):
                code, result, _raw = self.measure(FakeTransport(status=status), "--runs", "2")
                self.assertEqual((code, result["errors"], result["ttftMs"]), (2, {expected: 2}, None))

    def test_broken_streams_are_failures(self) -> None:
        cases = {
            "truncated": ((TEXT,), "incomplete_stream"),
            "connection lost": ((TEXT, http.client.IncompleteRead(b"")), "network_error"),
            "too slow": ((21.0, TEXT, DONE), "timeout"),
            "no text": ((ROLE, STOP, DONE), "invalid_response"),
            "not json": ((b"data: <html>\n",), "invalid_response"),
        }
        for name, (stream, expected) in cases.items():
            with self.subTest(name):
                code, result, _raw = self.measure(FakeTransport(*stream), "--runs", "1")
                self.assertEqual((code, result["errors"]), (2, {expected: 1}))

    def test_finish_reason_ends_a_stream_without_done(self) -> None:
        code, _result, _raw = self.measure(FakeTransport(TEXT, STOP), "--runs", "1")
        self.assertEqual(code, 0)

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
