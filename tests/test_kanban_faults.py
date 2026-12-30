"""Fehlermatrix und Selbstreparatur: Erkennung, Leiter, Beweis, Meta-Breaker, Neustart.

Echte Datenbank, echter Breaker und echte Git-Repos in einem Temp-Verzeichnis. Kein Netz, kein Modell.
"""

import json
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from orchestrator.kanban.config import KanbanConfig
from orchestrator.kanban.faults import MAX_STEPS_PER_TASK, FaultMonitor, classify, drill, load_catalog
from orchestrator.kanban.models import REPAIR_SKILL, TaskStatus
from orchestrator.kanban.runtime import build_runtime
from orchestrator.kanban.sandbox import SubprocessSandbox

OPENCODE_SOUL = "---\nruntime: opencode\n---\n\n## Mission\n\nTest\n"


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


class CommandSandbox(SubprocessSandbox):
    """Fuehrt ``runtime: command`` ohne Docker aus -- nur fuer Tests, im Betrieb verlangt das Docker."""

    _runtime = "command"


def command_soul(*argv):
    return f"---\nruntime: command\ncommand: {json.dumps(argv)}\n---\n\n## Mission\n\nTest\n"


class RecordingNotifier:
    def __init__(self):
        self.texts = []

    async def alert(self, text):
        self.texts.append(text)
        return True


class TestCatalog(unittest.TestCase):
    def test_every_example_hits_its_own_entry(self):
        for fault in load_catalog().values():
            with self.subTest(fault.id):
                self.assertEqual(classify(fault.example["reason"], fault.example["stderr"]).id, fault.id)
                self.assertLessEqual(set(fault.ladder), {"retry", "repair"})

    def test_stderr_decides_only_for_shell_errors(self):
        self.assertEqual(classify("Command failed with 1", "sh: No space left on device").id, "SYS-01")
        self.assertEqual(classify("ganz neu", "sh: No space left on device").id, "SYS-99")

    def test_missing_program_is_not_a_missing_file(self):
        for stderr in ("x.sh: 3: tcpdump: not found", "x.sh: line 3: tcpdump: command not found"):
            self.assertEqual(classify("Command failed with 127", stderr).id, "SHELL-05")
        for stderr in ("x.sh: 3: ./lauf.sh: not found", "sh: 1: tools/export: not found", ""):
            self.assertEqual(classify("Command failed with 127", stderr).id, "SHELL-01")

    def test_gate_output_does_not_hide_the_gate(self):
        reason = 'sandbox gate failed (exit 1): {"failed_stage": "unittest", "tail": "database is locked"}'
        self.assertEqual(classify(reason).id, "EXEC-03")


class TestFaultMonitor(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "test@example.invalid")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "init")
        self.config = KanbanConfig(
            repo_root=self.repo, stop_file=root / "STOP", sqlite_path=root / "k.db", sandbox="subprocess",
            workspace_dir=root / "ws", vault_dir=root / "vault",
        )
        self.rt = await build_runtime(self.config)
        self.notifier = RecordingNotifier()
        self.monitor = self.new_monitor()
        self.board = await self.rt.service.create_board("B", actor="test")
        await self.rt.service.create_worker(uid="arbeiter", name="A", skills=[], soul_md=OPENCODE_SOUL, actor="test")
        await self.monitor.start()

    async def asyncTearDown(self):
        await self.rt.close()
        self.tmp.cleanup()

    def new_monitor(self, **changes):
        return FaultMonitor(store=self.rt.store, service=self.rt.service, ledger=self.rt.ledger, notifier=self.notifier,
                            config=replace(self.config, **changes))

    async def add_repairer(self):
        await self.rt.service.create_worker(uid="reparatur", name="R", skills=[REPAIR_SKILL], soul_md=OPENCODE_SOUL, actor="test")

    async def new_task(self, title="T", repo=None):
        return (await self.rt.service.create_task(board_id=self.board.id, title=title, status=TaskStatus.READY,
                                                  workspace_repo=str(repo or self.repo), actor="test")).id

    async def fail(self, task_id, reason, stderr="", times=1):
        """Laesst den Task so scheitern, wie der Dispatcher es meldet."""
        for _ in range(times):
            task = await self.rt.store.cas_task(task_id, TaskStatus.READY, {"status": TaskStatus.IN_PROGRESS})
            out = self.config.workspace_dir / "runs" / f"{task_id}-a{task.attempts}" / "out"
            out.mkdir(parents=True, exist_ok=True)
            (out / "result.json").write_text(json.dumps({"result_payload": {"stderr": stderr}}))
            await self.rt.dispatcher.breaker.record_failure(task_id, "arbeiter", reason)

    async def finish(self, task_id):
        await self.rt.store.cas_task(task_id, TaskStatus.READY, {"status": TaskStatus.IN_PROGRESS})
        await self.rt.service.complete(task_id, {}, actor="test")

    async def merge_repair(self, repair_id, new_file=""):
        if new_file:
            (self.repo / new_file).write_text("1\n", encoding="utf-8")
            git(self.repo, "add", new_file)
        git(self.repo, "commit", "-q", "--allow-empty", "-m", f"Auto-merge Kanban Run {repair_id}-a0")
        await self.finish(repair_id)

    def incident(self):
        return list(self.monitor.incidents.values())[-1]

    async def status(self, task_id):
        return (await self.rt.store.get_task(task_id)).status

    async def test_repair_is_proven_by_the_original_task(self):
        await self.add_repairer()
        task_id = await self.new_task()
        await self.fail(task_id, "Command failed with 127", "sh: lauf.sh: not found", times=2)
        await self.monitor.tick()
        self.assertEqual(self.monitor.incidents, {})  # Versuche darunter gehoeren dem Breaker

        await self.fail(task_id, "Command failed with 127", "sh: lauf.sh: not found")
        await self.monitor.tick()
        self.assertEqual((self.incident().fault_id, self.incident().status), ("SHELL-01", "repairing"))
        repair = await self.rt.store.get_task(self.incident().repair_task_id)
        self.assertEqual((repair.required_skills, repair.workspace_repo), ([REPAIR_SKILL], str(self.repo)))
        self.assertIn("> sh: lauf.sh: not found", repair.description)

        await self.merge_repair(repair.id)
        await self.monitor.tick()
        self.assertEqual(self.incident().status, "probing")  # gemergt ist noch nicht behoben
        self.assertEqual(await self.status(task_id), TaskStatus.READY)

        await self.finish(task_id)
        await self.monitor.tick()
        self.assertEqual(self.incident().status, "closed")
        self.assertIn("git show", self.notifier.texts[0])
        await self.monitor.start()
        row = next(f for f in (await self.monitor.matrix())["faults"] if f["id"] == "SHELL-01")
        self.assertEqual((row["breaker"], row["seen"], row["repaired"]), ("closed", 3, 1))

    async def test_same_error_after_repair_goes_to_the_human(self):
        await self.add_repairer()
        task_id = await self.new_task()
        await self.fail(task_id, "Command failed with 127", times=3)
        await self.monitor.tick()
        await self.merge_repair(self.incident().repair_task_id)
        await self.monitor.tick()
        await self.fail(task_id, "Command failed with 127")  # ein Probelauf, nicht wieder drei
        await self.monitor.tick()
        self.assertEqual(self.incident().status, "escalated")
        self.assertEqual(await self.status(task_id), TaskStatus.BLOCKED)
        self.assertEqual(len(await self.rt.store.list_tasks()), 2)  # keine zweite Reparatur
        self.assertEqual(len(self.notifier.texts), 1)

    async def test_other_error_after_a_merged_repair_goes_to_the_human(self):
        await self.add_repairer()
        task_id = await self.new_task()
        await self.fail(task_id, "Command failed with 127", times=3)
        await self.monitor.tick()
        await self.merge_repair(self.incident().repair_task_id)
        await self.monitor.tick()
        await self.fail(task_id, "Command failed with 126", "./tcpdump: Permission denied")
        await self.monitor.tick()
        self.assertEqual((self.incident().fault_id, self.incident().status), ("SHELL-01", "escalated"))
        self.assertEqual(len(await self.rt.store.list_tasks()), 2)
        self.assertIn("git revert -m 1", self.notifier.texts[0])

    async def test_repair_that_adds_files_is_not_probed(self):
        await self.add_repairer()
        task_id = await self.new_task()
        await self.fail(task_id, "Command failed with 1", "No such file or directory: '/etc/anlage/messwerte.csv'", times=3)
        await self.monitor.tick()
        await self.merge_repair(self.incident().repair_task_id, "messwerte.csv")
        await self.monitor.tick()
        self.assertEqual((self.incident().status, await self.status(task_id)), ("escalated", TaskStatus.BLOCKED))
        self.assertIn("messwerte.csv", self.notifier.texts[0])
        self.assertIn("git revert -m 1", self.notifier.texts[0])

    async def test_repair_without_merge_is_not_a_repair(self):
        await self.add_repairer()
        task_id = await self.new_task()
        await self.fail(task_id, "Command failed with 127", times=3)
        await self.monitor.tick()
        await self.finish(self.incident().repair_task_id)
        await self.monitor.tick()
        self.assertEqual(self.incident().status, "escalated")
        self.assertIn("nichts eingebracht", self.incident().note)

    async def test_failed_repair_never_spawns_a_repair(self):
        await self.add_repairer()
        task_id = await self.new_task()
        await self.fail(task_id, "Command failed with 127", times=3)
        await self.monitor.tick()
        await self.fail(self.incident().repair_task_id, "Command failed with 127", times=3)
        await self.monitor.tick()
        await self.monitor.tick()
        self.assertEqual(self.incident().status, "escalated")
        self.assertEqual(len(await self.rt.store.list_tasks()), 2)

    async def test_ladder_retries_with_the_error_text_then_repairs(self):
        await self.add_repairer()
        task_id = await self.new_task()
        await self.fail(task_id, "Command failed with 1", "Summe falsch API_KEY=geheim123", times=3)
        await self.monitor.tick()
        task = await self.rt.store.get_task(task_id)
        self.assertEqual((task.status, self.incident().status), (TaskStatus.READY, "probing"))
        self.assertIn("Summe falsch", task.description)
        self.assertNotIn("geheim123", task.description)
        await self.fail(task_id, "Command failed with 1", "Summe falsch")
        await self.monitor.tick()
        self.assertEqual((self.incident().status, self.incident().steps), ("repairing", ["retry", "repair"]))

    async def test_missing_repair_worker_is_reported(self):
        await self.fail(await self.new_task(), "Command failed with 127", times=3)
        await self.monitor.tick()
        self.assertEqual(self.incident().status, "escalated")
        self.assertIn("Kein Reparatur-Worker", self.notifier.texts[0])

    async def test_human_faults_are_never_repaired(self):
        await self.add_repairer()
        task_id = await self.new_task()
        await self.rt.service.block(task_id, 'sandbox gate parked: x {"failed_stage": "policy"}', actor="system")
        await self.monitor.tick()
        self.assertEqual((self.incident().fault_id, self.incident().status), ("EXEC-01", "escalated"))
        self.assertEqual(len(await self.rt.store.list_tasks()), 1)

    async def test_operator_block_is_not_a_fault(self):
        await self.rt.service.block(await self.new_task(), "Command failed with 127", actor="cli")
        await self.monitor.tick()
        self.assertEqual(self.monitor.incidents, {})

    async def test_meta_breaker_halts_and_resumes_after_reset(self):
        await self.add_repairer()
        await self.fail(await self.new_task("a"), "Command failed with 127", times=3)
        await self.monitor.tick()
        self.assertEqual(self.incident().status, "repairing")
        second = await self.new_task("b")
        await self.fail(second, "Command failed with 126", times=3)
        await self.monitor.tick()
        self.assertTrue(self.monitor.halted)
        self.assertEqual(self.incident().status, "open")
        await self.merge_repair(next(iter(self.monitor.incidents.values())).repair_task_id)
        await self.monitor.tick()  # angehalten: auch kein Probelauf
        self.assertTrue(self.monitor.halted)
        self.assertEqual(await self.monitor.reset("SHELL-01", actor="test"), 1)
        await self.monitor.tick()
        self.assertFalse(self.monitor.halted)
        self.assertEqual(next(i for i in self.monitor.incidents.values() if second in i.task_ids).status, "repairing")

    async def test_unstaffed_task_is_reported_once(self):
        await self.rt.service.create_task(board_id=self.board.id, title="M", status=TaskStatus.READY,
                                          required_skills=("modbus",), actor="test")
        await self.monitor.tick()
        await self.monitor.tick()
        self.assertEqual(self.incident().fault_id, "SYS-07")
        self.assertEqual(len(self.notifier.texts), 1)
        self.assertIn("modbus", self.notifier.texts[0])

    async def test_state_survives_a_restart_and_dispatcher_fix_waits_for_it(self):
        await self.add_repairer()
        task_id = await self.new_task()
        await self.fail(task_id, "Internal error: kaputt", times=3)
        await self.monitor.tick()
        await self.merge_repair(self.incident().repair_task_id)
        await self.monitor.tick()
        await self.monitor.tick()
        self.assertEqual(self.incident().status, "restart")
        self.assertEqual(await self.status(task_id), TaskStatus.BLOCKED)

        self.monitor = self.new_monitor()
        await self.monitor.start()  # nur ansehen (CLI, API) loest nichts aus
        self.assertEqual(self.incident().status, "restart")
        await self.monitor.tick()
        self.assertEqual(self.incident().status, "probing")
        self.assertEqual(self.monitor.seen["SYS-08"], 3)

    async def test_reading_the_matrix_does_not_swallow_failures(self):
        await self.fail(await self.new_task(), "Command failed with 127", times=3)
        await self.monitor.start()
        await self.monitor.tick()
        self.assertEqual(len(self.monitor.incidents), 1)

    async def test_history_before_the_first_start_is_ignored(self):
        await self.fail(await self.new_task(), "Command failed with 127", times=3)
        await self.rt.ledger.verify()
        config = replace(self.config, sqlite_path=Path(self.tmp.name) / "alt.db")
        rt = await build_runtime(config)
        try:
            await rt.ledger.append(actor="system", action="system.dispatcher_error", category="system", payload={"error": "alt"})
            await rt.faults.start()
            await rt.faults.tick()
            self.assertEqual(rt.faults.incidents, {})
        finally:
            await rt.close()

    async def test_switch_off_only_observes(self):
        await self.add_repairer()
        self.monitor = self.new_monitor(self_repair=False)
        task_id = await self.new_task()
        await self.fail(task_id, "Command failed with 127", times=3)
        await self.monitor.tick()
        self.assertEqual(self.incident().status, "open")
        self.assertEqual(len(await self.rt.store.list_tasks()), 1)

    async def test_switch_off_also_stops_running_repairs(self):
        await self.add_repairer()
        self.monitor = self.new_monitor(meta_breaker_threshold=9)  # zwei Fehler zugleich, ohne Meta-Breaker
        waiting = await self.new_task()  # Fix gemergt, wartet auf den Neustart
        await self.fail(waiting, "Internal error: kaputt", times=3)
        await self.monitor.tick()
        await self.merge_repair(self.incident().repair_task_id)
        await self.monitor.tick()
        running = await self.new_task()  # Reparatur fertig, Probelauf stuende an
        await self.fail(running, "Command failed with 127", times=3)
        await self.monitor.tick()
        await self.merge_repair(self.incident().repair_task_id)

        self.monitor = self.new_monitor(self_repair=False, meta_breaker_threshold=9)
        await self.monitor.tick()
        self.assertEqual([await self.status(t) for t in (waiting, running)], [TaskStatus.BLOCKED] * 2)

        self.monitor = self.new_monitor(meta_breaker_threshold=9)  # wieder eingeschaltet: geht dort weiter
        await self.monitor.tick()
        self.assertEqual([await self.status(t) for t in (waiting, running)], [TaskStatus.READY] * 2)

    async def test_switch_off_keeps_waiting_tasks_blocked(self):
        await self.add_repairer()
        first, second = await self.new_task("a"), await self.new_task("b")
        for task_id in (first, second):
            await self.fail(task_id, "Command failed with 1", "Summe falsch", times=3)
        await self.monitor.tick()
        await self.finish(first)
        self.monitor = self.new_monitor(self_repair=False)
        await self.monitor.tick()
        self.assertEqual(await self.status(second), TaskStatus.BLOCKED)

    async def test_step_budget_survives_changing_faults(self):
        await self.add_repairer()
        task_id = await self.new_task()
        await self.fail(task_id, "Command failed with 1", "Ausgabe A", times=3)
        await self.monitor.tick()
        probes = 0
        while await self.status(task_id) == TaskStatus.READY and probes < 10:
            probes += 1
            reason = "hollow_completion" if probes % 2 else "Command failed with 1"
            await self.fail(task_id, reason, "Ausgabe " + "ABCDEFGHIJK"[probes])
            await self.monitor.tick()
        self.assertEqual(self.incident().status, "escalated")
        self.assertLessEqual(probes, MAX_STEPS_PER_TASK)

    async def test_same_error_in_another_repo_is_its_own_incident(self):
        await self.add_repairer()
        other = Path(self.tmp.name) / "other"
        git(self.repo, "clone", "-q", str(self.repo), str(other))
        for repo in (self.repo, other):
            await self.fail(await self.new_task(repo=repo), "Command failed with 127", "sh: lauf.sh: not found", times=3)
        await self.monitor.tick()
        repairs = [await self.rt.store.get_task(i.repair_task_id) for i in self.monitor.incidents.values()]
        self.assertEqual({r.workspace_repo for r in repairs}, {str(self.repo), str(other)})

    async def test_repair_worker_takes_no_ordinary_tasks(self):
        await self.rt.store.cas_worker("arbeiter", None, {"status": "disabled"})
        await self.add_repairer()
        await self.new_task()
        report = await self.rt.dispatcher.tick(wait=True)
        self.assertEqual(report.assigned, 0)


class TestRealShellFailure(unittest.IsolatedAsyncioTestCase):
    """Ganzer Weg mit echten Prozessen: Shell-Fehler, Reparatur, Gate, Merge, Probelauf.

    Statt eines Modells repariert ein festes Skript; geprueft ist der Kreislauf, nicht die Klugheit des Workers.
    """

    async def test_broken_script_is_repaired_and_original_completes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            git(repo, "init", "-q", "-b", "main")
            git(repo, "config", "user.email", "test@example.invalid")
            git(repo, "config", "user.name", "Test")
            (repo / "lauf.sh").write_text("if true; then echo fertig\n")
            git(repo, "add", "lauf.sh")
            git(repo, "commit", "-q", "-m", "init")
            gate = root / "gate.py"
            gate.write_text("import sys; sys.exit(0)\n")
            config = KanbanConfig(
                repo_root=repo, stop_file=root / "STOP", sqlite_path=root / "k.db", sandbox="subprocess", gate_script=gate,
                workspace_dir=root / "ws", vault_dir=root / "vault", breaker_cooldown_s=0.0,
            )
            rt = await build_runtime(config)
            try:
                rt.dispatcher.sandbox = CommandSandbox(config)
                board = await rt.service.create_board("B", actor="test")
                await rt.service.create_worker(uid="shell", name="S", skills=[], actor="test", soul_md=command_soul("sh", "lauf.sh"))
                fix = "printf 'if true; then echo fertig; fi\\n' > lauf.sh && git commit -qam 'fi ergaenzt'"
                await rt.service.create_worker(uid="reparatur", name="R", skills=[REPAIR_SKILL], actor="test",
                                               soul_md=command_soul("sh", "-c", fix))
                task = await rt.service.create_task(board_id=board.id, title="lauf.sh ausfuehren", status=TaskStatus.READY,
                                                    workspace_repo=str(repo), actor="test")
                await rt.faults.start()
                for _ in range(8):
                    await rt.dispatcher.tick(wait=True)
                    await rt.faults.tick()
                done = await rt.store.get_task(task.id)
                self.assertEqual(done.status, TaskStatus.COMPLETED, done.block_reason)
                self.assertEqual(done.result_payload["stdout"], "fertig\n")
                (incident,) = rt.faults.incidents.values()
                self.assertEqual((incident.fault_id, incident.status), ("SHELL-03", "closed"))
                self.assertTrue(incident.note.startswith("behoben"))
                self.assertEqual(await rt.ledger.verify(), [])
            finally:
                await rt.close()


class TestDrill(unittest.IsolatedAsyncioTestCase):
    async def test_every_shutdown_path(self):
        for fault_id in load_catalog():
            with self.subTest(fault_id):
                result = await drill(fault_id)
                self.assertTrue(result["ok"], result)

    async def test_unknown_id(self):
        with self.assertRaises(ValueError):
            await drill("NIX-01")
