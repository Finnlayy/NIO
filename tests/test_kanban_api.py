"""Tests fuer die Kanban-FastAPI-Schicht (WP-07)."""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

try:
    import fastapi
    from fastapi.testclient import TestClient
except ImportError:
    fastapi = None  # type: ignore

from apollo.ciel.dag_state import DAGLineageView
from apollo.ciel.policy_gate import ApprovalTicket
from orchestrator.kanban.config import KanbanConfig
from orchestrator.kanban.models import AuditEntry, Experience, KanbanBoard, KanbanTask, RustLimb, Worker
from orchestrator.kanban.runtime import build_runtime

if fastapi is not None:
    from orchestrator.kanban.api import (
        ApprovalTicketOut,
        AuditEntryOut,
        BoardOut,
        DagLineageOut,
        ExperienceOut,
        RustLimbOut,
        TaskOut,
        WorkerOut,
        build_app,
    )


@unittest.skipUnless(fastapi is not None, "FastAPI nicht installiert")
class KanbanApiTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)

        # Write some secrets
        self.api_token = "secret123"
        self.config = KanbanConfig(
            repo_root=self.root,
            store="sqlite",
            sqlite_path=self.root / "kanban.db",
            bus="memory",
            sandbox="subprocess",
            workspace_dir=self.root / "workspace",
            vault_dir=self.root / "vault",
            api_token=self.api_token,
            apollo_token="apollo456",
            stop_file=self.root / "runtime" / "STOP",
        )
        self.runtime = await build_runtime(self.config)
        self.app = build_app(self.runtime)
        self.client = TestClient(self.app)

        # Pre-populate some basic entities directly
        self.board = await self.runtime.service.create_board("test-board", actor="test")

    async def asyncTearDown(self) -> None:
        await self.runtime.close()
        self.temp_dir.cleanup()

    def test_stop_routes_use_the_configured_stop_file(self) -> None:
        headers = {"Authorization": f"Bearer {self.api_token}"}
        self.assertEqual(self.client.post("/api/v1/kanban/stop").status_code, 401)
        self.assertEqual(self.client.post("/api/v1/kanban/stop", headers=headers).status_code, 200)
        self.assertTrue(self.config.stop_file.exists())
        self.assertEqual(self.client.delete("/api/v1/kanban/stop", headers=headers).status_code, 200)
        self.assertFalse(self.config.stop_file.exists())
        self.assertEqual(self.client.delete("/api/v1/kanban/stop", headers=headers).status_code, 200)

    def test_fault_matrix_routes(self) -> None:
        headers = {"Authorization": f"Bearer {self.api_token}"}
        self.assertEqual(self.client.get("/api/v1/faults").status_code, 401)
        matrix = self.client.get("/api/v1/faults", headers=headers).json()
        self.assertTrue(all(f["breaker"] == "closed" for f in matrix["faults"]))
        self.assertTrue(self.client.post("/api/v1/faults/SHELL-01/test", headers=headers).json()["ok"])
        self.assertEqual(self.client.post("/api/v1/faults/SHELL-01/reset", headers=headers).json(), {"ok": True, "closed": 0})
        self.assertEqual(self.client.post("/api/v1/faults/NIX-01/test", headers=headers).status_code, 404)
        self.assertEqual(self.client.post("/api/v1/faults/NIX-01/reset", headers=headers).status_code, 404)

    def test_model_parity(self) -> None:
        """Pydantic-Out-Modelle muessen 1:1 die Felder der Dataclasses haben."""
        mapping = {
            TaskOut: KanbanTask,
            WorkerOut: Worker,
            ExperienceOut: Experience,
            AuditEntryOut: AuditEntry,
            BoardOut: KanbanBoard,
            RustLimbOut: RustLimb,
            DagLineageOut: DAGLineageView,  # Dataclass
            ApprovalTicketOut: ApprovalTicket,  # Pydantic-Modell
        }
        for out_model, source_model in mapping.items():
            out_fields = set(out_model.model_fields.keys())
            source_fields = set(getattr(source_model, "model_fields", None) or source_model.__dataclass_fields__.keys())
            self.assertEqual(out_fields, source_fields, f"Mismatch in {out_model.__name__} vs {source_model.__name__}")

    def test_task_create_is_idempotent(self) -> None:
        headers = {"Authorization": f"Bearer {self.api_token}"}
        body = {"board_id": self.board.id, "title": "Sprachbefehl", "idempotency_key": "voice-0001"}
        first = self.client.post("/api/v1/kanban/tasks", json=body, headers=headers)
        again = self.client.post("/api/v1/kanban/tasks", json=body, headers=headers)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(first.json()["id"], again.json()["id"])
        listed = self.client.get(f"/api/v1/kanban/tasks?board_id={self.board.id}", headers=headers).json()
        self.assertEqual(len(listed), 1)
        other = self.client.post("/api/v1/kanban/tasks", json={**body, "title": "Anderer"}, headers=headers)
        self.assertEqual(other.status_code, 409)
        bad = self.client.post("/api/v1/kanban/tasks", json={**body, "idempotency_key": "x"}, headers=headers)
        self.assertEqual(bad.status_code, 422)

    def test_apollo_token_only_reaches_ui_routes(self) -> None:
        """Apollos Token deckt nur die UI-Routen ab, nie Code-Ausfuehrung oder Audit."""
        apollo = {"Authorization": "Bearer apollo456"}
        operator = {"Authorization": f"Bearer {self.api_token}"}
        allowed = [
            ("get", "/api/v1/kanban/boards"),
            ("get", "/api/v1/kanban/tasks"),
            ("get", "/api/v1/workers"),
            ("post", "/api/v1/kanban/stop"),
            ("delete", "/api/v1/kanban/stop"),
        ]
        for method, path in allowed:
            self.assertEqual(getattr(self.client, method)(path, headers=apollo).status_code, 200, path)
        denied = [
            ("get", "/api/v1/audit"),
            ("get", "/api/v1/audit/verify"),
            ("get", "/api/v1/rust-limbs"),
            ("post", "/api/v1/rust-limbs/x/invoke"),
            ("post", "/api/v1/workers/x/spawn"),
            ("post", "/api/v1/kanban/tasks/x/transition"),
            ("get", "/api/v1/kanban/tasks/x"),
        ]
        for method, path in denied:
            self.assertEqual(self.client.request(method.upper(), path, headers=apollo).status_code, 401, path)
        self.assertEqual(self.client.get("/api/v1/audit", headers=operator).status_code, 200)

    def test_auth_missing(self) -> None:
        resp = self.client.get("/api/v1/kanban/boards")
        self.assertEqual(resp.status_code, 401)

    def test_auth_invalid(self) -> None:
        resp = self.client.get("/api/v1/kanban/boards", headers={"Authorization": "Bearer wrong"})
        self.assertEqual(resp.status_code, 401)

    def test_crud_board_and_task(self) -> None:
        headers = {"Authorization": f"Bearer {self.api_token}"}

        # List boards
        resp = self.client.get("/api/v1/kanban/boards", headers=headers)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.json()), 1)
        self.assertEqual(resp.json()[0]["name"], "test-board")

        # Create task
        resp = self.client.post("/api/v1/kanban/tasks", json={
            "board_id": self.board.id,
            "title": "API Task",
            "description": "desc"
        }, headers=headers)
        self.assertEqual(resp.status_code, 200)
        task_id = resp.json()["id"]

        # Get task
        resp = self.client.get(f"/api/v1/kanban/tasks/{task_id}", headers=headers)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["task"]["title"], "API Task")

        # Transition task (valid)
        resp = self.client.post(f"/api/v1/kanban/tasks/{task_id}/transition", json={
            "target": "backlog",
            "reason": "moving"
        }, headers=headers)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["status"], "backlog")

        # Transition task (invalid: conflict -> expecting backlog, passing blocked)
        resp = self.client.post(f"/api/v1/kanban/tasks/{task_id}/transition", json={
            "target": "ready",
            "expected": "blocked"
        }, headers=headers)
        self.assertEqual(resp.status_code, 409)

    def test_tool_call_invalid_token(self) -> None:
        resp = self.client.post("/api/v1/kanban/tools/kanban_show", json={"arguments": {}},
                                headers={"Authorization": "Bearer not-a-task-token"})
        self.assertEqual(resp.status_code, 401)

    def test_operator_routes_closed_without_token(self) -> None:
        self.runtime.config = replace(self.config, api_token="")
        resp = self.client.get("/api/v1/kanban/boards", headers={"Authorization": "Bearer anything"})
        self.assertEqual(resp.status_code, 503)

    async def test_tool_token_is_scoped_to_its_task(self) -> None:
        own = await self.runtime.service.create_task(board_id=self.board.id, title="own", actor="test")
        other = await self.runtime.service.create_task(board_id=self.board.id, title="other", actor="test")
        await self.runtime.tokens.put("tok-own", {"task_id": own.id, "worker_uid": "alpha"}, 60)
        headers = {"Authorization": "Bearer tok-own"}

        resp = self.client.post("/api/v1/kanban/tools/kanban_show", json={"arguments": {}}, headers=headers)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["task"]["id"], own.id)

        resp = self.client.post("/api/v1/kanban/tools/kanban_show", json={"arguments": {"task_id": other.id}}, headers=headers)
        self.assertEqual(resp.status_code, 403)

        # Das Operator-Token gilt nicht als Task-Token und umgekehrt.
        resp = self.client.get("/api/v1/kanban/boards", headers=headers)
        self.assertEqual(resp.status_code, 401)

    def test_unknown_task_is_404(self) -> None:
        headers = {"Authorization": f"Bearer {self.api_token}"}
        self.assertEqual(self.client.get("/api/v1/kanban/tasks/t-000000000000", headers=headers).status_code, 404)

    def test_rust_limb_registry(self) -> None:
        headers = {"Authorization": f"Bearer {self.api_token}"}
        limb = {"name": "pricer", "version": "0.1.0", "contract_version": "1", "endpoint": "http://127.0.0.1:9"}
        self.assertEqual(self.client.post("/api/v1/rust-limbs", json=limb, headers=headers).status_code, 200)
        self.assertEqual(self.client.get("/api/v1/rust-limbs", headers=headers).json(), [limb])
        self.assertTrue((self.root / "runtime" / "kanban" / "rust_limbs.json").is_file())
        resp = self.client.post("/api/v1/rust-limbs/pricer/invoke", json={"request_id": "r1", "operation": "x"}, headers=headers)
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(self.client.get("/api/v1/audit/verify", headers=headers).json()["ok"], True)


if __name__ == "__main__":
    unittest.main()
