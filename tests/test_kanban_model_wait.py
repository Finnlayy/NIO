"""Abnahmetest: Ist kein Modell verfuegbar, wartet NIO, statt Versuche zu verbrennen.

Am 2026-12-30 war das Gratis-Kontingent leer. Drei Versuche waren nach vier Minuten verbraucht, die Aufgabe
blieb blockiert und im Ergebnis stand nur ``opencode_exit_1``. Das Modul ``model_wait`` baut NIO selbst; bis es
existiert, wird dieser Test uebersprungen.

Kein Netz, kein Modell: OpenCode ist ein Skript, die Uhr ist gestellt. Die Fehlerzeile hat die Form, die
OpenCode 1.19.6 gegen einen Attrappen-Server ausgibt.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestrator.kanban.audit import AuditLedger
from orchestrator.kanban.breaker import CircuitBreaker
from orchestrator.kanban.config import KanbanConfig
from orchestrator.kanban.decomposer import ChecklistDecomposer
from orchestrator.kanban.dispatcher import Dispatcher
from orchestrator.kanban.models import KanbanBoard, KanbanTask, TaskStatus, Worker, WorkerStatus
from orchestrator.kanban.sandbox import SandboxResult
from orchestrator.kanban.store import SqliteKanbanStore
from orchestrator.kanban.worker_entry import _run_opencode
from tests.test_kanban_dispatcher import FakeBus, FakeHeartbeats, FakeLocks, FakeService, FakeTokens, FakeVault

MODULE = "orchestrator.kanban.model_wait"
READY = importlib.util.find_spec(MODULE) is not None
UID = "w1-1111-1111-1111"


def error_line(status: int | None, message: str) -> str:
    data: dict[str, object] = {"message": message, "isRetryable": status != 401, "metadata": {}}
    if status is not None:
        data["statusCode"] = status
    return json.dumps({"type": "error", "timestamp": 0, "sessionID": "ses_x", "error": {"name": "APIError", "data": data}})


@unittest.skipUnless(READY, f"{MODULE} gibt es noch nicht")
class TestWorkerNamesTheCause(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        git = ["git", "-c", "user.name=test", "-c", "user.email=test@nio.invalid"]
        subprocess.run([*git, "init", "-q"], cwd=self.work, check=True)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "init"], cwd=self.work, check=True)

    def run_with(self, *lines: str) -> tuple[str, str, dict]:
        script = self.root / "opencode"
        script.write_text("#!/bin/sh\ncat <<'ENDE'\n" + "\n".join(lines) + "\nENDE\nexit 1\n", encoding="utf-8")
        script.chmod(0o755)
        env = {"NIO_KANBAN_OPENCODE_BIN": str(script), "NIO_KANBAN_OPENCODE_HOME": str(self.root / "home")}
        with mock.patch.dict(os.environ, env):
            return _run_opencode("Mission", {"title": "T", "description": "D"}, self.work)

    def test_unavailable_model_is_named(self) -> None:
        for status in (429, 502, 503, 504):
            with self.subTest(status=status):
                result, reason, payload = self.run_with(error_line(status, "All models exhausted: 40 routes checked"))
                self.assertEqual((result, reason), ("failed", "model_unavailable"))
                self.assertEqual(
                    payload["error"], {"name": "APIError", "status": status, "message": "All models exhausted: 40 routes checked"}
                )

    def test_other_errors_keep_their_reason_but_show_the_cause(self) -> None:
        for status in (401, None):
            with self.subTest(status=status):
                _, reason, payload = self.run_with(error_line(status, "Invalid API key"))
                self.assertEqual(reason, "opencode_exit_1")
                self.assertEqual((payload["error"]["status"], payload["error"]["message"]), (status, "Invalid API key"))

    def test_exit_without_error_line_is_not_guessed(self) -> None:
        # t-fc5685225456-a0: Exit 1 mit einem Ereignis, Ursache unbekannt.
        _, reason, payload = self.run_with(json.dumps({"type": "step_start", "part": {"type": "step-start"}}))
        self.assertEqual(reason, "opencode_exit_1")
        self.assertFalse(payload.get("error"))


class ScriptedSandbox:
    """Spielt je Lauf den naechsten Grund ab; ``None`` heisst: Absturz ohne ``result.json``, ``""`` heisst Erfolg."""

    def __init__(self) -> None:
        self.reasons: list[str | None] = []
        self.runs = 0

    async def run(self, spec, *, on_heartbeat):
        reason = self.reasons[self.runs]
        self.runs += 1
        out = spec.run_dir / "out"
        out.mkdir(parents=True, exist_ok=True)
        if reason is not None:
            status = "failed" if reason else "completed"
            (out / "result.json").write_text(json.dumps({"status": status, "reason": reason, "result_payload": {}}), encoding="utf-8")
        return SandboxResult(exit_code=0 if reason == "" else 1, timed_out=False, cancelled=False, out_dir=out, stderr_tail="")

    async def cancel(self, run_id):
        pass


class RecordingNotifier:
    def __init__(self) -> None:
        self.texts: list[str] = []

    async def alert(self, text: str) -> None:
        self.texts.append(text)


@unittest.skipUnless(READY, f"{MODULE} gibt es noch nicht")
class TestDispatcherWaits(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.store = SqliteKanbanStore(":memory:")
        await self.store.init()
        await self.store.create_board(KanbanBoard(id="b1", name="B1"))
        await self.store.create_task(KanbanTask(id="1", board_id="b1", title="T", status=TaskStatus.READY))
        await self.store.upsert_worker(Worker(uid=UID, name="W1", skills=[], status=WorkerStatus.IDLE))
        self.ledger = AuditLedger(self.store)
        self.notifier = RecordingNotifier()
        self.sandbox = ScriptedSandbox()
        bus = FakeBus()
        self.dispatcher = Dispatcher(
            store=self.store, service=FakeService(self.store, bus, self.ledger), locks=FakeLocks(), heartbeats=FakeHeartbeats(),
            tokens=FakeTokens(), sandbox=self.sandbox, vault=FakeVault(), decomposer=ChecklistDecomposer(),
            breaker=CircuitBreaker(store=self.store, ledger=self.ledger, notifier=self.notifier, bus_service=bus, threshold=3, cooldown_s=60),
            config=KanbanConfig(workspace_dir=root / "ws", vault_dir=root / "vault"), owner_id="test",
        )
        self.now = 1000.0
        self.dispatcher.model_wait = importlib.import_module(MODULE).ModelWait(clock=lambda: self.now)

    async def asyncTearDown(self) -> None:
        await self.store.close()
        self.tmp.cleanup()

    async def tick_after(self, seconds: float) -> int:
        """Stellt die Uhr vor, laesst einen Takt laufen und liefert die Zahl aller Laeufe bisher."""
        self.now += seconds
        await self.dispatcher.tick(wait=True)
        return self.sandbox.runs

    async def task(self) -> KanbanTask:
        task = await self.store.get_task("1")
        assert task is not None
        return task

    async def test_waits_longer_each_time_and_then_finishes(self) -> None:
        self.sandbox.reasons = ["model_unavailable"] * 5 + [""]
        self.assertEqual(await self.tick_after(0), 1)
        for run, wait in enumerate((900, 3600, 14400, 14400, 14400), start=1):
            self.assertEqual(await self.tick_after(wait - 1), run, f"zu frueh nach Lauf {run}")
            self.assertEqual(await self.tick_after(1), run + 1, f"zu spaet nach Lauf {run}")
        self.assertEqual((await self.task()).status, TaskStatus.COMPLETED)

    async def test_waiting_is_not_a_failure(self) -> None:
        self.sandbox.reasons = ["model_unavailable"] * 4
        for wait in (0, 900, 3600, 14400):
            await self.tick_after(wait)
        task, worker = await self.task(), await self.store.get_worker(UID)
        self.assertEqual((task.status, task.attempts, task.assigned_worker_uid, task.started_at), (TaskStatus.READY, 0, None, None))
        self.assertEqual((worker.fail_count, worker.status), (0, WorkerStatus.IDLE))
        actions = [e.action for e in await self.ledger.entries(after_seq=0, limit=100)]
        self.assertEqual(actions.count("task.model_wait"), 4)
        self.assertFalse({"task.retry", "task.circuit_open"} & set(actions))  # sonst startet faults.py eine Reparatur

    async def test_the_human_hears_about_a_long_wait_once(self) -> None:
        self.sandbox.reasons = ["model_unavailable"] * 5
        for wait, alerts in ((0, 0), (900, 0), (3600, 1), (14400, 1), (14400, 1)):
            await self.tick_after(wait)
            self.assertEqual(len(self.notifier.texts), alerts)

    async def test_real_failures_still_count(self) -> None:
        self.sandbox.reasons = ["model_unavailable", "opencode_exit_1", "opencode_exit_1", "opencode_exit_1"]
        await self.tick_after(0)
        await self.tick_after(900)
        self.assertEqual((await self.task()).attempts, 1)
        await self.tick_after(0)
        await self.tick_after(0)
        self.assertEqual((await self.task()).status, TaskStatus.BLOCKED)

    async def test_crash_after_a_wait_does_not_read_the_old_result(self) -> None:
        self.sandbox.reasons = ["model_unavailable", None]
        await self.tick_after(0)
        await self.tick_after(900)
        self.assertEqual((await self.task()).attempts, 1)

    async def test_other_tasks_do_not_wait_along(self) -> None:
        self.sandbox.reasons = ["model_unavailable", ""]
        await self.tick_after(0)
        await self.store.create_task(KanbanTask(id="2", board_id="b1", title="T2", status=TaskStatus.READY))
        self.assertEqual(await self.tick_after(1), 2)
        self.assertEqual((await self.store.get_task("2")).status, TaskStatus.COMPLETED)


if __name__ == "__main__":
    unittest.main()
