"""Manas/Ciel-Brücke: Resolver, Limb-Factory und ausführbare Cold-Storage-Spiegelung.

Die Tests nutzen eigene Runtime- und Workspace-Verzeichnisse. Das echte
``workspace/`` und ``runtime/`` bleiben unberührt. Limb-Aufrufe starten echte
Subprozesse (Echo bzw. erzeugte Accessories).
"""

from __future__ import annotations

import ast
import asyncio
import tempfile
import unittest
from pathlib import Path

from apollo.ciel import ColdStorageRegistry, build_ciel_layer
from apollo.ciel.manas import analyse_problem_deterministic, is_voice_approval_attempt
from core.config import NeuConfig
from core.protocol import Result
from orchestrator.capability_resolver import CapabilityResolver
from orchestrator.ciel_bridge import CielOrchestratorBridge, derive_params_for_operation
from orchestrator.limb_factory import LimbFactory, _render_limb_source
from orchestrator.runner import LimbRegistry, Orchestrator

from . import REPO_ROOT


class ManasCielBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="manas-ciel-")
        self.tmp = Path(self._tmp.name)
        self.runtime = self.tmp / "runtime"
        self.workspace = self.tmp / "workspace"
        self.runtime.mkdir()
        self.workspace.mkdir()
        self.config = NeuConfig.load(
            REPO_ROOT,
            mode="dev",
            runtime_dir=self.runtime,
            workspace_dir=self.workspace,
        )
        self.registry_file = Path(REPO_ROOT) / "limbs" / "registry.json"
        self.registry_before = self.registry_file.read_bytes()

    def tearDown(self) -> None:
        self.assertEqual(self.registry_file.read_bytes(), self.registry_before)
        self._tmp.cleanup()

    def _resolver(self) -> CapabilityResolver:
        return CapabilityResolver(self.config, limb_factory=LimbFactory(REPO_ROOT, workspace_dir=self.workspace))

    def test_voice_approval_is_blocked(self) -> None:
        self.assertTrue(is_voice_approval_attempt("/approve ticket"))
        plan = self._resolver().resolve("/approve ticket", source="voice")
        self.assertEqual(plan.decision, "blocked")
        self.assertEqual(plan.blast_radius, "red")
        self.assertIn("typed-only", plan.blocked_reason)

    def test_planned_limb_is_not_activated(self) -> None:
        plan = self._resolver().resolve("openmanus.collect", auto_create_limb=False)
        self.assertEqual(plan.decision, "blocked")
        self.assertIn("nicht aktiv", plan.blocked_reason)

    def test_readonly_mode_blocks_accessory_creation(self) -> None:
        plan = self._resolver().resolve("neuen limb erstellen fuer Wetterdaten", allow_write=False)
        self.assertEqual(plan.decision, "blocked")
        self.assertIn("Read-only", plan.blocked_reason)
        self.assertFalse((self.workspace / "limbs").exists())

    def test_ping_resolves_to_echo(self) -> None:
        plan = self._resolver().resolve("sys.ping", auto_create_limb=False, allow_write=False)
        self.assertEqual(plan.decision, "use_existing_limb")
        assert plan.chosen is not None
        self.assertEqual(plan.chosen.identifier, "echo.sys.ping")
        self.assertEqual(plan.blast_radius, "green")

    def test_default_limb_mirror_stays_schema_only(self) -> None:
        limb_registry = LimbRegistry(self.config)
        mirror = ColdStorageRegistry.from_limb_registry(limb_registry)
        self.assertIn("echo.sys.ping", mirror)
        self.assertIsNone(mirror.get_handler("echo.sys.ping"))
        record = mirror.require("echo.sys.echo")
        self.assertEqual(record.parameters.get("type"), "object")

    def test_operation_schemas_enrich_mirrored_tools(self) -> None:
        limb_registry = LimbRegistry(self.config)
        resolver = self._resolver()
        mirror = ColdStorageRegistry.from_limb_registry(limb_registry, operation_schemas=resolver.operations_map())
        echo = mirror.require("echo.sys.echo")
        self.assertIn("message", echo.parameters.get("properties", {}))
        self.assertIn("message", echo.required_state_keys)
        self.assertTrue(echo.is_deterministic)

    def test_limb_executor_makes_active_tools_callable(self) -> None:
        calls: list[tuple[str, str, dict[str, object]]] = []

        def executor(limb: str, operation: str, arguments: dict[str, object]) -> dict[str, object]:
            calls.append((limb, operation, dict(arguments)))
            return {"ok": True, "operation": operation}

        limb_registry = LimbRegistry(self.config)
        mirror = ColdStorageRegistry.from_limb_registry(limb_registry, limb_executor=executor)
        handler = mirror.get_handler("echo.sys.ping")
        self.assertIsNotNone(handler)
        assert handler is not None
        result = asyncio.run(handler({}))
        self.assertEqual(result["ok"], True)
        self.assertEqual(calls, [("echo", "sys.ping", {})])

    def test_build_ciel_layer_copies_limb_handlers(self) -> None:
        def executor(limb: str, operation: str, arguments: dict[str, object]) -> dict[str, str]:
            return {"limb": limb, "operation": operation, "n": str(arguments.get("n", ""))}

        async def _run() -> None:
            layer = await build_ciel_layer(
                limb_registry=LimbRegistry(self.config),
                limb_executor=executor,
            )
            self.assertIsNotNone(layer.registry.get_handler("echo.sys.ping"))
            handler = layer.registry.get_handler("echo.sys.ping")
            assert handler is not None
            payload = await handler({})
            self.assertEqual(payload["limb"], "echo")

        asyncio.run(_run())

    def test_generated_limb_escapes_docstring_injection(self) -> None:
        source = _render_limb_source(
            slug="probe",
            class_name="ProbeLimb",
            description='boese """ \nimport os\nos.system("id")\n""" ende',
            keywords=["probe"],
            default_objective="probe",
        )
        ast.parse(source)
        self.assertIn("LIMB_DESCRIPTION = ", source)
        self.assertNotIn('Zweck: boese """', source)

    def test_factory_writes_only_inside_configured_workspace(self) -> None:
        factory = LimbFactory(REPO_ROOT, workspace_dir=self.workspace)
        spec = factory.create_and_verify(
            "Wetterdaten lokal zusammenfassen",
            preferred_name="wetterprobe",
            description="Lokales Wetter-Accessory",
        )
        self.assertTrue(spec.verified, spec.verification_note)
        self.assertTrue((self.workspace / "limbs" / "wetterprobe_limb.py").is_file())
        self.assertFalse((Path(REPO_ROOT) / "workspace" / "limbs" / "wetterprobe_limb.py").exists())
        result = factory.execute_accessory("wetterprobe", "wetterprobe.ping", {})
        parsed = Result.from_dict(result)
        self.assertEqual(parsed.status, "success")
        self.assertEqual(parsed.operation, "wetterprobe.ping")
        self.assertEqual(parsed.limb_name, "wetterprobe")
        self.assertEqual(parsed.output.get("limb"), "wetterprobe")

    def _bridge(self) -> CielOrchestratorBridge:
        return CielOrchestratorBridge(self.config, orchestrator=Orchestrator(self.config, quiet=True))

    def test_bridge_creates_and_runs_accessory(self) -> None:
        report = asyncio.run(self._bridge().execute_request("neuen limb erstellen fuer Wetterdaten", preferred_limb_name="wetter"))
        self.assertTrue(report.ok, report.final_answer)
        self.assertEqual(report.decision, "create_new_limb")
        self.assertEqual(Result.from_dict(report.result).operation, "wetter.run")

    def test_partial_result_is_not_success(self) -> None:
        report = asyncio.run(
            self._bridge().execute_request("sys.simulate", params={"mode": "partial"}, auto_create_limb=False)
        )
        self.assertFalse(report.ok)
        self.assertEqual(report.result["status"], "partial")
        self.assertEqual(report.result["status_report"]["remaining"], ["Teil B"])
        self.assertIn("Teil B", report.final_answer)

    def test_vault_query_drops_command_phrase(self) -> None:
        cases = {
            "Such im Vault nach NIO": "NIO",
            "Suche im Vault nach NIO": "NIO",
            "find in vault NIO": "NIO",
            "search for NIO in the vault": "NIO",
            "vault search NIO": "NIO",
            "vault.search NIO": "NIO",
            "NIO Architektur": "NIO Architektur",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(derive_params_for_operation("vault.search", text)["query"], expected)

    def test_bridge_runs_echo_through_orchestrator(self) -> None:
        bridge = self._bridge()
        report = asyncio.run(
            bridge.execute_request(
                "echo CIEL-Grenzkarte",
                params={"message": "CIEL-Grenzkarte"},
                auto_create_limb=False,
                allow_write=False,
            )
        )
        self.assertTrue(report.ok, report.final_answer)
        self.assertEqual(report.decision, "use_existing_limb")
        assert report.chosen_option is not None
        self.assertEqual(report.chosen_option.limb, "echo")
        payload = report.result
        self.assertIsInstance(payload, dict)
        assert isinstance(payload, dict)
        self.assertEqual(payload.get("status"), "success")
        output = payload.get("output") or {}
        self.assertEqual(output.get("echo"), "CIEL-Grenzkarte")
        self.assertTrue(any(self.runtime.joinpath("archive").rglob("*")))

    def test_analyse_marks_new_limb_request(self) -> None:
        analysis = analyse_problem_deterministic("Bitte einen neuen Limb erstellen")
        self.assertTrue(analysis.wants_new_limb)


if __name__ == "__main__":
    unittest.main()
