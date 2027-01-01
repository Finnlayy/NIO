"""Abnahmetest fuer den Einbau der Modellwahl in den Dispatcher (Finns zwei harte Regeln).

Ein ``opencode``-Worker startet nur mit einem erlaubten Modell und bekommt dazu genau den
FreeLLMAPI-Schluessel. Fehlt etwas, startet er nicht. NIO baut den Einbau selbst; bis
``model_routing.py`` existiert, wird der Test uebersprungen.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from orchestrator.kanban import worker_entry
from orchestrator.kanban.audit import AuditLedger
from orchestrator.kanban.breaker import CircuitBreaker
from orchestrator.kanban.config import KanbanConfig
from orchestrator.kanban.decomposer import ChecklistDecomposer
from orchestrator.kanban.dispatcher import Dispatcher
from orchestrator.kanban.models import KanbanBoard, KanbanTask, TaskStatus, Worker, WorkerStatus
from orchestrator.kanban.notify import NullNotifier
from orchestrator.kanban.sandbox import SandboxResult, SandboxSpec
from orchestrator.kanban.store import SqliteKanbanStore
from tests.test_kanban_dispatcher import FakeBus, FakeHeartbeats, FakeLocks, FakeService, FakeTokens, FakeVault

REPO = Path(__file__).resolve().parent.parent
ROUTES_FILE = REPO / "orchestrator" / "kanban" / "model_routes.json"
KEY = "freellmapi-test-0123456789"
FREMD = "anderer-anbieter-9876543210"
TASK_ID = "t-000000000001"


class RecordingSandbox:
    """Merkt sich jeden Start und spielt ein Ergebnis des OpenCode-Workers nach."""

    def __init__(self, fehler: dict[str, Any] | None = None) -> None:
        self.fehler = fehler
        self.specs: list[SandboxSpec] = []

    async def run(self, spec: SandboxSpec, *, on_heartbeat: Any) -> SandboxResult:
        self.specs.append(spec)
        await on_heartbeat()
        out = spec.run_dir / "out"
        out.mkdir(parents=True, exist_ok=True)
        ok = self.fehler is None
        (out / "result.json").write_text(json.dumps({
            "status": "completed" if ok else "failed", "reason": "" if ok else "opencode_exit_1", "result_payload": self.fehler or {},
        }))
        return SandboxResult(exit_code=0 if ok else 1, timed_out=False, cancelled=False, out_dir=out, stderr_tail="")

    async def cancel(self, run_id: str) -> None:
        pass


@unittest.skipUnless(importlib.util.find_spec("orchestrator.kanban.model_routing"), "Modellwahl noch nicht gebaut")
class TestModellwahlImDispatcher(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.rules = self.root / "modell-regeln.json"
        code = json.loads(ROUTES_FILE.read_text(encoding="utf-8"))["tasks"]["code"]
        # ``auto`` bleibt aussen vor: die Reihenfolge der festen Modelle zeigt den Wechsel je Versuch.
        self.modelle = [m for m in code if m != "auto"]
        self.write_rules(self.modelle)
        # Port 0 ist nie erreichbar: der Test darf das echte Gateway nicht fragen.
        env = {
            "NIO_KANBAN_MODEL_RULES": str(self.rules), "NIO_KANBAN_FREELLMAPI_URL": "http://127.0.0.1:0/v1",
            "FREELLMAPI_KEY": KEY, "ANDERER_API_KEY": FREMD, "NIO_KANBAN_OPENCODE_TIMEOUT_S": "19001",
        }
        self.env = mock.patch.dict(os.environ, env)
        self.env.start()
        self.store = SqliteKanbanStore(":memory:")
        await self.store.init()
        await self.store.create_board(KanbanBoard(id="b1", name="B1"))
        self.ledger = AuditLedger(self.store)

    async def asyncTearDown(self) -> None:
        await self.store.close()
        self.env.stop()
        self.tmp.cleanup()

    def write_rules(self, kostenlos: list[str], verboten: list[str] | None = None) -> None:
        self.rules.write_text(json.dumps({"kostenlos": kostenlos, "verboten": verboten or []}), encoding="utf-8")

    async def dispatch(self, sandbox: RecordingSandbox, *, allow: tuple[str, ...] = ("FREELLMAPI_KEY", "ANDERER_API_KEY"),
                       attempts: int = 0, runtime: str = "opencode") -> KanbanTask:
        await self.store.create_task(KanbanTask(
            id=TASK_ID, board_id="b1", title="T", status=TaskStatus.READY, required_skills=["code"], attempts=attempts,
        ))
        await self.store.upsert_worker(Worker(
            uid="w1-1111-1111-1111", name="W1", skills=["code"], status=WorkerStatus.IDLE, soul_md=f"---\nruntime: {runtime}\n---\n",
        ))
        bus = FakeBus()
        await Dispatcher(
            store=self.store, service=FakeService(self.store, bus, self.ledger), locks=FakeLocks(),
            heartbeats=FakeHeartbeats(), tokens=FakeTokens(), sandbox=sandbox,
            breaker=CircuitBreaker(store=self.store, ledger=self.ledger, notifier=NullNotifier(), bus_service=bus,
                                   threshold=99, cooldown_s=60),
            vault=FakeVault(), decomposer=ChecklistDecomposer(), owner_id="test",
            config=KanbanConfig(workspace_dir=self.root / "ws", vault_dir=self.root / "vault", secret_allowlist=allow),
        ).tick(wait=True)
        task = await self.store.get_task(TASK_ID)
        assert task is not None
        return task

    async def assert_kein_start(self, grund: str, **kwargs: Any) -> None:
        sandbox = RecordingSandbox()
        task = await self.dispatch(sandbox, **kwargs)
        self.assertEqual(sandbox.specs, [])
        self.assertEqual(task.status, TaskStatus.BLOCKED)
        self.assertIn(grund, task.block_reason or "")

    async def test_ohne_regeldatei_startet_nichts(self) -> None:
        self.rules.unlink()
        await self.assert_kein_start("no_allowed_model")

    async def test_ohne_regeldatei_und_ohne_freigabe_startet_nichts(self) -> None:
        # Kein Rueckfall auf die Schluessel anderer Anbieter.
        self.rules.unlink()
        sandbox = RecordingSandbox()
        task = await self.dispatch(sandbox, allow=("ANDERER_API_KEY",))
        self.assertEqual((sandbox.specs, task.status), ([], TaskStatus.BLOCKED))

    async def test_alles_verboten_startet_nichts(self) -> None:
        self.write_rules(self.modelle, ["*"])
        await self.assert_kein_start("no_allowed_model")

    async def test_schluessel_nicht_freigegeben(self) -> None:
        await self.assert_kein_start("freellmapi_key_missing", allow=("ANDERER_API_KEY",))

    async def test_schluessel_fehlt(self) -> None:
        with mock.patch.dict(os.environ, {"FREELLMAPI_KEY": ""}):
            await self.assert_kein_start("freellmapi_key_missing")

    async def test_worker_bekommt_modell_und_nur_den_freellmapi_schluessel(self) -> None:
        sandbox = RecordingSandbox()
        task = await self.dispatch(sandbox, allow=("FREELLMAPI_KEY", "ANDERER_API_KEY", "NIO_KANBAN_OPENCODE_TIMEOUT_S"))
        self.assertEqual(task.status, TaskStatus.COMPLETED)
        env = dict(sandbox.specs[0].secrets)
        self.assertEqual(env["NIO_KANBAN_OPENCODE_MODEL"], f"freellmapi/{self.modelle[0]}")
        self.assertEqual(env["FREELLMAPI_KEY"], KEY)
        self.assertNotIn(FREMD, env.values())
        # Steuerwerte sind keine Schluessel und muessen den Worker weiter erreichen.
        self.assertEqual(env["NIO_KANBAN_OPENCODE_TIMEOUT_S"], "19001")

    async def test_ledger_nennt_modell_aber_nie_den_schluessel(self) -> None:
        await self.dispatch(RecordingSandbox())
        eintraege = [repr(e) for e in await self.store.list_audit()]
        self.assertTrue(any("worker.spawn" in e and self.modelle[0] in e for e in eintraege))
        self.assertNotIn(KEY, "".join(eintraege))

    async def test_neuer_versuch_nimmt_das_naechste_modell(self) -> None:
        sandbox = RecordingSandbox()
        await self.dispatch(sandbox, attempts=1)
        self.assertEqual(sandbox.specs[0].secrets["NIO_KANBAN_OPENCODE_MODEL"], f"freellmapi/{self.modelle[1]}")

    async def test_fragt_das_eingestellte_gateway_ohne_den_dienst_anzuhalten(self) -> None:
        rufe: list[tuple[Any, ...]] = []

        def modelle(*args: Any, **_kwargs: Any) -> frozenset[str]:
            with self.assertRaises(RuntimeError):  # In der Ereignisschleife hielte der Abruf alle Worker an.
                asyncio.get_running_loop()
            rufe.append(args)
            return frozenset({self.modelle[2]})

        sandbox = RecordingSandbox()
        with mock.patch("orchestrator.kanban.dispatcher.available_models", modelle):
            await self.dispatch(sandbox)
        self.assertEqual(rufe, [("http://127.0.0.1:0/v1", KEY)])
        self.assertEqual(sandbox.specs[0].secrets["NIO_KANBAN_OPENCODE_MODEL"], f"freellmapi/{self.modelle[2]}")

    async def test_andere_worker_bleiben_unveraendert(self) -> None:
        self.rules.unlink()
        sandbox = RecordingSandbox()
        await self.dispatch(sandbox, allow=("ANDERER_API_KEY",), runtime="command")
        self.assertEqual(dict(sandbox.specs[0].secrets), {"ANDERER_API_KEY": FREMD})

    async def _grund(self, fehler: dict[str, Any]) -> str:
        with mock.patch.object(CircuitBreaker, "record_failure", autospec=True) as record:
            await self.dispatch(RecordingSandbox(fehler))
        record.assert_awaited_once()
        await self.store.close()
        self.store = SqliteKanbanStore(":memory:")
        await self.store.init()
        await self.store.create_board(KanbanBoard(id="b1", name="B1"))
        self.ledger = AuditLedger(self.store)
        return str(record.await_args.args[3])

    async def test_kontingent_und_ueberlast_sind_erkennbar(self) -> None:
        for text in ("HTTP 429 Too Many Requests", "status: 502", "Error 503: overloaded", "RESOURCE_EXHAUSTED",
                     "Quota exceeded", "Rate limit reached", "rate_limit_exceeded"):
            with self.subTest(text=text):
                for feld in ("stderr_tail", "raw_tail"):
                    self.assertEqual(await self._grund({feld: text}), "model_quota_or_overload")

    async def test_fehlermeldung_von_opencode_zaehlt(self) -> None:
        # So kommt ein leeres Kontingent wirklich an: als JSON-Zeile, stderr bleibt leer.
        for status, text, grund in (
            (429, "Bad request", "model_quota_or_overload"), (502, "Bad Gateway", "model_quota_or_overload"),
            (503, "", "model_quota_or_overload"), (None, "All models exhausted", "model_quota_or_overload"),
            (401, "Invalid API key", "opencode_exit_1"),
        ):
            with self.subTest(status=status, text=text):
                error = {"name": "APIError", "status": status, "message": text}
                self.assertEqual(await self._grund({"stderr_tail": "", "error": error}), grund)

    async def test_normale_fehler_gelten_nicht_als_kontingentfehler(self) -> None:
        for text in ("AssertionError: 4295 != 1", "Port 15030 belegt", "id=a429f", "SyntaxError: invalid syntax"):
            with self.subTest(text=text):
                self.assertEqual(await self._grund({"stderr_tail": text}), "opencode_exit_1")


@unittest.skipUnless(importlib.util.find_spec("orchestrator.kanban.model_routing"), "Modellwahl noch nicht gebaut")
class TestModellAnOpencode(unittest.TestCase):
    def _run(self, script: str, env: dict[str, str] | None = None) -> tuple[list[str], dict[str, Any]]:
        """Startet ein nachgestelltes ``opencode``; liefert dessen Argumente und den Payload."""
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            subprocess.run(["git", "init", "-q", str(work)], check=True)
            binary = Path(tmp) / "opencode"
            binary.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {tmp}/argv\n{script}\n", encoding="utf-8")
            binary.chmod(0o755)
            with mock.patch.dict(os.environ, {"NIO_KANBAN_OPENCODE_BIN": str(binary), "NIO_KANBAN_OPENCODE_HOME": tmp}):
                os.environ.pop("NIO_KANBAN_OPENCODE_MODEL", None)
                os.environ.update(env or {})
                _status, _reason, payload = worker_entry._run_opencode("", {"title": "T"}, work)
            return (Path(tmp) / "argv").read_text(encoding="utf-8").splitlines(), payload

    def test_modell_wird_uebergeben(self) -> None:
        argv, _ = self._run("exit 0", {"NIO_KANBAN_OPENCODE_MODEL": "freellmapi/x"})
        self.assertEqual(argv[argv.index("--model") + 1], "freellmapi/x")

    def test_ohne_modell_bleibt_der_aufruf_wie_bisher(self) -> None:
        argv, payload = self._run("exit 0")
        self.assertNotIn("--model", argv)
        self.assertFalse(payload.get("error"))

    def test_fehlerzeile_landet_im_payload(self) -> None:
        zeile = json.dumps({"type": "error", "error": {"name": "APIError", "data": {"message": "leer", "statusCode": 429}}})
        _, payload = self._run(f"echo '{zeile}'; exit 1")
        self.assertEqual(payload["error"], {"name": "APIError", "status": 429, "message": "leer"})


if __name__ == "__main__":
    unittest.main()
