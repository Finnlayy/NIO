"""E.D.I.T.H. Sandbox-Gate (``tools/selfcode/sandbox_gate.py``): Vertrag, Stufen, Fail-Closed.

Echte Git-Repos und echte Subprozesse in einem eigenen Temp-Verzeichnis (nie ``workspace/``).
Geprueft wird der Dispatcher-Vertrag (Exit 0/1/2, genau eine JSON-Zeile, ``passed`` /
``failed_stage`` / ``error``), die vier Stufen inklusive der Policy-Regel *Regel von Finn*
(Tests kommen aus dem Live-Repo, Aenderungen an ``tests/*`` sind rot), das Ledger und die
Integration mit ``Dispatcher.run_sandbox_gate`` -- dort diesmal mit dem echten Skript statt
des Testdoubles aus ``tests/test_kanban_dispatcher_gate.py``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from dataclasses import replace
from pathlib import Path

from orchestrator.kanban.audit import AuditLedger
from orchestrator.kanban.breaker import CircuitBreaker
from orchestrator.kanban.config import KanbanConfig
from orchestrator.kanban.decomposer import ChecklistDecomposer
from orchestrator.kanban.dispatcher import Dispatcher
from orchestrator.kanban.models import KanbanBoard
from orchestrator.kanban.notify import NullNotifier
from orchestrator.kanban.store import SqliteKanbanStore
from tests.test_kanban_dispatcher import FakeBus, FakeHeartbeats, FakeLocks, FakeSandbox, FakeService, FakeTokens, FakeVault
from tools.selfcode import sandbox_gate

from . import REPO_ROOT

GATE_SCRIPT = REPO_ROOT / "tools" / "selfcode" / "sandbox_gate.py"

#: Im Gate selbst (``NIO_GATE_IN_GATE=1``) prueft sich das Gate nicht selbst rekursiv.
IN_GATE = os.environ.get("NIO_GATE_IN_GATE") == "1"

LIB_OK = "def add(a, b):\n    return a + b\n"
LIB_BROKEN = "def add(a, b):\n    return a + b + 1\n"
LIB_SYNTAX = "def add(a, b\n"
TEST_LIB = "import unittest\n\nfrom lib import add\n\n\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 2), 4)\n"
TEST_SLOW = "import time\nimport unittest\n\n\nclass T(unittest.TestCase):\n    def test_slow(self):\n        time.sleep(5)\n"
CONFIG = json.dumps({"human_only_globs": ["neu.config.json", "core/policy.py"], "denied_globs": ["runtime/*", "*.log"]})


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("GIT_AUTHOR_NAME", "test")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@example.invalid")
    env.setdefault("GIT_COMMITTER_NAME", "test")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@example.invalid")
    return env


class RepoFixture:
    """Live-Repo mit einer Funktion, einem Test und einer Minimalkonfiguration; dazu Worktrees als Worker-Branches."""

    def __init__(self, root: Path, *, test_source: str = TEST_LIB, with_tests: bool = True) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.live = root / "live"
        self.live.mkdir()
        self._git("init", "-q", "-b", "main")
        (self.live / "docs").mkdir()
        (self.live / "docs" / "x.md").write_text("Doku\n", encoding="utf-8")
        (self.live / "lib.py").write_text(LIB_OK, encoding="utf-8")
        (self.live / "neu.config.json").write_text(CONFIG, encoding="utf-8")
        if with_tests:
            (self.live / "tests").mkdir()
            (self.live / "tests" / "__init__.py").write_text("", encoding="utf-8")
            (self.live / "tests" / "test_lib.py").write_text(test_source, encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "init")
        self.runtime = root / "runtime"
        self.sandbox_root = root / "sandboxes"
        self.sandbox_root.mkdir()

    def _git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.live), *args], check=True, capture_output=True, text=True, env=_git_env()
        ).stdout

    def branch(self, name: str, files: dict[str, str]) -> Path:
        """Worktree auf neuem Branch mit ``files`` (relativ -> Inhalt), committet."""
        worktree = self.root / f"wt-{name}"
        self._git("worktree", "add", "-q", "-b", name, str(worktree))
        for rel, content in files.items():
            target = worktree / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        subprocess.run(["git", "-C", str(worktree), "add", "-A"], check=True, capture_output=True, env=_git_env())
        subprocess.run(
            ["git", "-C", str(worktree), "commit", "-q", "-m", name], check=True, capture_output=True, env=_git_env()
        )
        return worktree

    def cleanup(self) -> None:
        for worktree in self.root.glob("wt-*"):
            subprocess.run(["git", "-C", str(self.live), "worktree", "remove", "--force", str(worktree)], capture_output=True)
        shutil.rmtree(self.root, ignore_errors=True)


def run_gate(worktree: Path, fixture: RepoFixture, **overrides) -> tuple[int, sandbox_gate.Report]:
    defaults = {
        "budget_s": 60.0,
        "sandbox_root": fixture.sandbox_root,
        "ledger_root": fixture.runtime,
    }
    defaults.update(overrides)
    return sandbox_gate.run_gate(worktree, "run-test", fixture.live, **defaults)


@unittest.skipIf(IN_GATE, "läuft selbst im Gate: keine rekursive Selbstprüfung")
class TestSandboxGateVerdicts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="nio-gate-test-")
        self.fixture = RepoFixture(Path(self.tmp.name))
        self.addCleanup(self.fixture.cleanup)
        self.addCleanup(self.tmp.cleanup)

    def test_green_branch_passes_all_stages(self):
        worktree = self.fixture.branch("green", {"docs/y.md": "neu\n"})
        code, report = run_gate(worktree, self.fixture)
        self.assertEqual(code, sandbox_gate.EXIT_GREEN)
        self.assertTrue(report.passed)
        self.assertIsNone(report.failed_stage)
        self.assertIsNone(report.error)
        self.assertEqual(report.changed_files, ["docs/y.md"])
        self.assertEqual(report.merge_base, report.live_head)
        for stage in ("policy", "compile", "unittest"):
            self.assertEqual(report.stages[stage].status, "passed", stage)
        self.assertGreaterEqual(report.stages["unittest"].detail["ran"], 1)
        self.assertEqual(report.stages["unittest"].detail["verdict"], "OK")
        # Kein orchestrator/-Paket im Mini-Repo: Smoke wird uebersprungen, nicht erfunden.
        self.assertEqual(report.stages["smoke"].status, "skipped")

    def test_broken_code_is_unittest_red_without_error(self):
        worktree = self.fixture.branch("red", {"lib.py": LIB_BROKEN})
        code, report = run_gate(worktree, self.fixture)
        self.assertEqual(code, sandbox_gate.EXIT_RED)
        self.assertFalse(report.passed)
        self.assertEqual(report.failed_stage, "unittest")
        self.assertIsNone(report.error)  # Code-Rot -> Dispatcher lehnt ab und wiederholt, parkt nicht
        detail = report.stages["unittest"].detail
        self.assertEqual(detail["verdict"], "FAILED")
        self.assertEqual(detail["failures"], 1)
        self.assertTrue(any("AssertionError" in line for line in detail["tail"]))

    def test_syntax_error_is_compile_red_and_skips_unittest(self):
        worktree = self.fixture.branch("syn", {"lib.py": LIB_SYNTAX})
        code, report = run_gate(worktree, self.fixture)
        self.assertEqual(code, sandbox_gate.EXIT_RED)
        self.assertEqual(report.failed_stage, "compile")
        self.assertIsNone(report.error)
        self.assertNotIn("unittest", report.stages)

    def test_changed_tests_are_policy_red(self):
        """Regel von Finn: Ein Branch, der tests/* aendert, wird nicht geprueft, sondern gemeldet."""
        worktree = self.fixture.branch("pol", {"tests/test_lib.py": TEST_LIB + "\n# zusaetzlich\n"})
        code, report = run_gate(worktree, self.fixture)
        self.assertEqual(code, sandbox_gate.EXIT_RED)
        self.assertEqual(report.failed_stage, "policy")
        self.assertIsNone(report.error)  # Policy-Rot parkt den Task (Mensch), kein Retry
        violations = report.stages["policy"].detail["violations"]
        self.assertEqual(violations, [{"path": "tests/test_lib.py", "pattern": "tests/*", "reason": "always_protected"}])
        self.assertNotIn("prepare", report.stages)  # nichts kopiert, nichts ausgefuehrt

    def test_gate_itself_is_policy_red(self):
        worktree = self.fixture.branch("gate", {"tools/selfcode/sandbox_gate.py": "# boes\n"})
        _, report = run_gate(worktree, self.fixture)
        self.assertEqual(report.failed_stage, "policy")
        self.assertEqual(report.stages["policy"].detail["violations"][0]["pattern"], "tools/selfcode/*")

    def test_human_only_glob_from_live_config_is_policy_red(self):
        worktree = self.fixture.branch("cfg", {"neu.config.json": CONFIG + "\n"})
        _, report = run_gate(worktree, self.fixture)
        self.assertEqual(report.failed_stage, "policy")
        self.assertEqual(report.stages["policy"].detail["violations"][0]["reason"], "human_only")

    def test_denied_glob_is_policy_red(self):
        worktree = self.fixture.branch("denied", {"runtime/x.log": "log\n"})
        _, report = run_gate(worktree, self.fixture)
        self.assertEqual(report.failed_stage, "policy")
        self.assertEqual(report.stages["policy"].detail["violations"][0]["reason"], "denied")

    def test_no_tests_is_red_not_green(self):
        """Fail-closed: Ein Live-Repo ohne Tests liefert kein gruenes Gate."""
        fixture = RepoFixture(Path(self.tmp.name) / "notests", with_tests=False)
        self.addCleanup(fixture.cleanup)
        worktree = fixture.branch("green", {"docs/y.md": "neu\n"})
        code, report = run_gate(worktree, fixture)
        self.assertEqual(code, sandbox_gate.EXIT_RED)
        self.assertEqual(report.failed_stage, "unittest")
        self.assertEqual(report.stages["unittest"].detail["ran"], 0)

    def test_budget_exhausted_is_reported_as_error(self):
        fixture = RepoFixture(Path(self.tmp.name) / "slow", test_source=TEST_SLOW)
        self.addCleanup(fixture.cleanup)
        worktree = fixture.branch("green", {"docs/y.md": "neu\n"})
        code, report = run_gate(worktree, fixture, budget_s=1.0)
        self.assertEqual(code, sandbox_gate.EXIT_RED)
        self.assertEqual(report.failed_stage, "unittest")
        self.assertIn("Budget", report.error or "")
        self.assertTrue(report.stages["unittest"].detail["timeout"])

    def test_worktree_without_git_is_preparation_error(self):
        plain = Path(self.tmp.name) / "plain"
        plain.mkdir()
        code, report = run_gate(plain, self.fixture)
        self.assertEqual(code, sandbox_gate.EXIT_RED)
        self.assertIsNone(report.failed_stage)
        self.assertIn("kein Git-Checkout", report.error or "")

    def test_live_repo_missing_is_usage_error(self):
        with self.assertRaises(sandbox_gate.GateUsageError):
            sandbox_gate.run_gate(self.fixture.live, "x", Path(self.tmp.name) / "fehlt")

    def test_sandbox_copy_is_removed_afterwards(self):
        worktree = self.fixture.branch("green", {"docs/y.md": "neu\n"})
        run_gate(worktree, self.fixture)
        self.assertEqual(list(self.fixture.sandbox_root.iterdir()), [])
        # Und im Worktree wie im Live-Repo wurde nichts angefasst (nur der committete Stand gelesen).
        self.assertEqual(git(worktree, "status", "--porcelain", "--untracked-files=all").strip(), "")
        self.assertEqual(git(self.fixture.live, "status", "--porcelain").strip(), "")

    def test_worktree_owned_tests_never_reach_the_overlay(self):
        """Regel von Finn: Ein Branch mit eigenen tests/ ist policy-rot, bevor die Ueberblendung ueberhaupt laeuft."""
        worktree = self.fixture.branch("green", {"docs/y.md": "neu\n", "tests/test_lib.py": TEST_LIB + "\n# eigene Aenderung\n"})
        code, report = run_gate(worktree, self.fixture)
        self.assertEqual(code, sandbox_gate.EXIT_RED)
        self.assertEqual(report.failed_stage, "policy")
        self.assertEqual(report.stages["policy"].detail["violations"][0]["path"], "tests/test_lib.py")
        self.assertNotIn("prepare", report.stages)


class TestSandboxGateLedgerAndCli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="nio-gate-cli-")
        self.fixture = RepoFixture(Path(self.tmp.name))
        self.addCleanup(self.fixture.cleanup)
        self.addCleanup(self.tmp.cleanup)

    def test_ledger_and_system_log_record_the_verdict(self):
        green = self.fixture.branch("green", {"docs/y.md": "neu\n"})
        red = self.fixture.branch("red", {"lib.py": LIB_BROKEN})
        run_gate(green, self.fixture)
        run_gate(red, self.fixture)
        ledger_path = self.fixture.runtime / "ledger" / "execution.jsonl"
        self.assertTrue(ledger_path.is_file(), "runtime/ ist fuer Limbs gesperrt, das Gate schreibt als Ring-1")
        entries = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual([entry["seq"] for entry in entries], [1, 2])
        self.assertEqual([entry["event"] for entry in entries], ["VERIFY", "VERIFY"])
        self.assertEqual([entry["verifier_kernel"] for entry in entries], ["E.D.I.T.H.", "E.D.I.T.H."])
        self.assertEqual([entry["verification_exit_code"] for entry in entries], [0, 1])
        self.assertEqual([entry["noir_risk_tier"] for entry in entries], ["YELLOW", "YELLOW"])
        self.assertEqual(entries[1]["detail"]["failed_stage"], "unittest")
        self.assertIn("[nexus] VERIFY", (self.fixture.runtime / "system.log").read_text(encoding="utf-8"))

    def _cli(self, *args: str) -> tuple[int, list[str]]:
        proc = subprocess.run(
            [sys.executable, str(GATE_SCRIPT), *args],
            capture_output=True,
            text=True,
            env=_git_env(),
            check=False,
        )
        return proc.returncode, [line for line in proc.stdout.splitlines() if line.strip()]

    def test_cli_prints_exactly_one_json_line(self):
        worktree = self.fixture.branch("green", {"docs/y.md": "neu\n"})
        code, lines = self._cli(
            "--worktree", str(worktree),
            "--run-id", "cli-1",
            "--live-repo", str(self.fixture.live),
            "--runtime-dir", str(self.fixture.runtime),
            "--sandbox-root", str(self.fixture.sandbox_root),
        )
        self.assertEqual(code, sandbox_gate.EXIT_GREEN)
        self.assertEqual(len(lines), 1)
        report = json.loads(lines[0])
        self.assertEqual(report["run_id"], "cli-1")
        self.assertEqual(report["gate"], "E.D.I.T.H.")
        self.assertTrue(report["passed"])
        self.assertIsNone(report["failed_stage"])
        self.assertIsNone(report["error"])

    def test_cli_usage_error_prints_json_and_exits_2(self):
        code, lines = self._cli("--worktree", str(self.fixture.live), "--run-id", "cli-2")  # --live-repo fehlt
        self.assertEqual(code, sandbox_gate.EXIT_USAGE)
        self.assertEqual(len(lines), 1)
        self.assertIn("Nutzungsfehler", json.loads(lines[0])["error"])

    def test_cli_red_reports_failed_stage(self):
        worktree = self.fixture.branch("red", {"lib.py": LIB_BROKEN})
        code, lines = self._cli(
            "--worktree", str(worktree), "--run-id", "cli-3", "--live-repo", str(self.fixture.live),
            "--runtime-dir", str(self.fixture.runtime), "--sandbox-root", str(self.fixture.sandbox_root),
        )
        self.assertEqual(code, sandbox_gate.EXIT_RED)
        report = json.loads(lines[0])
        self.assertEqual((report["passed"], report["failed_stage"], report["error"]), (False, "unittest", None))


@unittest.skipIf(IN_GATE, "läuft selbst im Gate: keine rekursive Selbstprüfung")
class TestDispatcherUsesRealGate(unittest.IsolatedAsyncioTestCase):
    """Schliesst den Kreis: Dispatcher-Vertrag gegen das echte Skript (statt des Testdoubles)."""

    async def test_green_merge_red_rejected_policy_parked(self):
        with tempfile.TemporaryDirectory(prefix="nio-gate-dispatch-") as tmp:
            root = Path(tmp)
            fixture = RepoFixture(root / "fx")
            try:
                store = SqliteKanbanStore(":memory:")
                await store.init()
                await store.create_board(KanbanBoard(id="b1", name="B1"))
                ledger = AuditLedger(store)
                config = KanbanConfig(gate_script=GATE_SCRIPT, gate_timeout_s=90.0)
                dispatcher = Dispatcher(
                    store=store,
                    service=FakeService(store, FakeBus(), ledger),
                    locks=FakeLocks(),
                    heartbeats=FakeHeartbeats(),
                    tokens=FakeTokens(),
                    sandbox=FakeSandbox(),
                    breaker=CircuitBreaker(store=store, ledger=ledger, notifier=NullNotifier(), bus_service=FakeBus(), threshold=3, cooldown_s=60.0),
                    vault=FakeVault(),
                    decomposer=ChecklistDecomposer(),
                    config=config,
                    owner_id="test_owner",
                )
                green = fixture.branch("green", {"docs/y.md": "neu\n"})
                red = fixture.branch("red", {"lib.py": LIB_BROKEN})
                policy = fixture.branch("pol", {"tests/test_lib.py": TEST_LIB + "\n# x\n"})

                decision = await dispatcher.run_sandbox_gate(green, "run-green", str(fixture.live))
                self.assertEqual(decision.kind, "merged", decision.reason)
                decision = await dispatcher.run_sandbox_gate(red, "run-red", str(fixture.live))
                self.assertEqual(decision.kind, "rejected", decision.reason)  # Code-Rot -> Retry
                decision = await dispatcher.run_sandbox_gate(policy, "run-pol", str(fixture.live))
                self.assertEqual(decision.kind, "parked", decision.reason)  # Policy -> Mensch
                # Fehlendes Skript ist Umgebung, nicht Code: parken (fail-closed), nie mergen.
                dispatcher.config = replace(config, gate_script=root / "fehlt" / "sandbox_gate.py")
                missing = await dispatcher.run_sandbox_gate(green, "run-missing", str(fixture.live))
                self.assertEqual(missing.kind, "parked")
                self.assertIn("sandbox gate missing", missing.reason)
                await store.close()
            finally:
                fixture.cleanup()


@unittest.skipIf(IN_GATE, "läuft selbst im Gate: keine rekursive Selbstprüfung")
@unittest.skipUnless((REPO_ROOT / ".git").exists(), "braucht den echten Checkout (.git)")
class TestGateOnThisRepository(unittest.TestCase):
    """Proof-of-Execution auf dem echten Repo: Worktree von HEAD, ein Doku-Commit, echtes Gate."""

    def test_worktree_of_head_with_docs_change_is_green(self):
        branch = f"gate-test-{uuid.uuid4().hex[:8]}"
        with tempfile.TemporaryDirectory(prefix="nio-gate-real-") as tmp:
            worktree = Path(tmp) / "wt"
            runtime = Path(tmp) / "runtime"
            subprocess.run(["git", "-C", str(REPO_ROOT), "worktree", "add", "-q", "-b", branch, str(worktree)], check=True, capture_output=True)
            try:
                (worktree / "docs" / f".{branch}.md").write_text("Gate-Test\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(worktree), "add", "-A"], check=True, capture_output=True, env=_git_env())
                subprocess.run(["git", "-C", str(worktree), "commit", "-q", "-m", "gate-test"], check=True, capture_output=True, env=_git_env())
                code, report = sandbox_gate.run_gate(
                    worktree, branch, REPO_ROOT, budget_s=120.0, tests=["tests.test_policy"],
                    sandbox_root=Path(tmp) / "sb", ledger_root=runtime,
                )
                self.assertEqual(code, sandbox_gate.EXIT_GREEN, report.error or report.failed_stage)
                self.assertTrue(report.passed)
                self.assertEqual(report.changed_files, [f"docs/.{branch}.md"])
                self.assertEqual(report.stages["smoke"].status, "passed")  # orchestrator --quiet status bootet
                self.assertGreaterEqual(report.stages["unittest"].detail["ran"], 20)
                self.assertGreaterEqual(len(json.loads((runtime / "ledger" / "execution.jsonl").read_text(encoding="utf-8").splitlines()[0])), 5)
            finally:
                subprocess.run(["git", "-C", str(REPO_ROOT), "worktree", "remove", "--force", str(worktree)], capture_output=True)
                subprocess.run(["git", "-C", str(REPO_ROOT), "branch", "-D", branch], capture_output=True)
                subprocess.run(["git", "-C", str(REPO_ROOT), "worktree", "prune"], capture_output=True)


if __name__ == "__main__":
    unittest.main()
