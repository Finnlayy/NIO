"""Limb-Factory — erstellt verifizierte neue Limb-Accessories unter ``workspace/limbs/``.

Wenn der Orchestrator ein Problem analysiert, alle bestehenden Limbs/Tools
recherchiert und **kein** aktiver Limb die Aufgabe abdecken kann, baut diese
Factory automatisch einen neuen, protokollkonformen Stdlib-Limb als Accessory:

1. ``workspace/limbs/<slug>_limb.py`` — erbt von ``limbs.base.LimbBase``,
   implementiert ``<slug>.ping`` und ``<slug>.run`` (ohne Shell-Interpolation,
   ohne ``eval``/``exec``, strikte JSON-Ausgabe auf stdout).
2. ``workspace/limbs/test_<slug>_limb.py`` — deterministischer Unit-Test.
3. ``workspace/limbs/<slug>.accessory.json`` — Manifest mit Parameter-Schema,
   Verifikationsnachweis und exakten Promotion-Patches fuer
   ``limbs/registry.json`` und ``protocol/operations.json``.

Constitution Guard: Diese Factory schreibt **niemals** direkt in
``limbs/registry.json``, ``protocol/operations.json`` oder andere
``human_only_globs``-Dateien. Erst nach expliziter menschlicher Freigabe
(Ticket) wird ein verifiziertes Accessory in das Kern-Register befoerdert.
Bis dahin ist es ueber ``workspace/limbs/accessories.json`` als Accessory
sofort fuer Ciel JIT und den Orchestrator auffindbar und isoliert ausfuehrbar.
"""

from __future__ import annotations

import json
import os
import py_compile
import re
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from apollo.ciel.manas import CreatedAccessorySpec, tokenize_objective
from core.atomic import atomic_write_bytes
from core.protocol import new_id, utc_now_iso

__all__ = ["ACCESSORIES_INDEX", "LimbFactory", "slugify_limb_name"]

ACCESSORIES_INDEX = "accessories.json"
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_MAX_SLUG_LEN = 32
_SUBPROCESS_TIMEOUT_S = 15.0


def slugify_limb_name(objective: str, preferred_name: str | None = None) -> str:
    """Erzeugt einen sicheren, deterministischen Python-/Limb-Bezeichner."""
    if preferred_name:
        tokens = [_SLUG_RE.sub("", preferred_name.lower())]
    else:
        tokens = [_SLUG_RE.sub("", tok) for tok in tokenize_objective(objective)[:3]]
    raw = "_".join(t for t in tokens if t and not t.startswith("limb"))
    raw = _SLUG_RE.sub("_", raw).strip("_")
    if not raw or raw[0].isdigit():
        raw = f"acc_{raw}" if raw else "acc_capability"
    return raw[:_MAX_SLUG_LEN].strip("_") or "acc_capability"


def _camel_class_name(slug: str) -> str:
    return "".join(part.capitalize() for part in slug.split("_") if part) + "Limb"


def _render_limb_source(
    *,
    slug: str,
    class_name: str,
    description: str,
    keywords: Sequence[str],
    default_objective: str,
) -> str:
    safe_desc = json.dumps(description, ensure_ascii=False)
    safe_keywords = json.dumps(list(keywords), ensure_ascii=False)
    safe_objective = json.dumps(default_objective, ensure_ascii=False)
    return f'''"""Automatisch erzeugtes NIO-Limb-Accessory: {slug}.

Zweck: siehe LIMB_DESCRIPTION
Erzeugt durch: orchestrator.limb_factory (Manas: Ciel / L.I.L.I.T.H. / JAUNE).
Status: Sandbox-Accessory unter workspace/limbs/ — Promotion nach limbs/registry.json
erfordert menschliche Freigabe (Constitution Guard).
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve()
_REPO_ROOT = next((p for p in _HERE.parents if (p / "core" / "protocol.py").is_file()), _HERE.parents[min(2, len(_HERE.parents) - 1)])
for _entry in (str(_REPO_ROOT / "limbs"), str(_REPO_ROOT)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from core.protocol import PROTOCOL_VERSION, ErrorCode, new_id, utc_now_iso  # noqa: E402

LIMB_NAME = "{slug}"
LIMB_VERSION = "0.1.0"
LIMB_DESCRIPTION = {safe_desc}
LIMB_KEYWORDS = {safe_keywords}
DEFAULT_OBJECTIVE = {safe_objective}


class {class_name}:
    """Protokollkonformes Stdlib-Accessory fuer '{slug}.ping' und '{slug}.run'."""

    name = LIMB_NAME
    version = LIMB_VERSION

    def handlers(self) -> dict[str, Callable[[Mapping[str, Any]], dict[str, Any]]]:
        return {{
            f"{{self.name}}.ping": self._ping,
            f"{{self.name}}.run": self._run,
        }}

    def _ping(self, params: Mapping[str, Any]) -> dict[str, Any]:
        return {{
            "limb": self.name,
            "version": self.version,
            "operations": sorted(self.handlers()),
            "keywords": list(LIMB_KEYWORDS),
            "protocol": PROTOCOL_VERSION,
            "accessory": True,
        }}

    def _run(self, params: Mapping[str, Any]) -> dict[str, Any]:
        objective = str(params.get("objective") or DEFAULT_OBJECTIVE).strip()
        payload = params.get("payload")
        if payload is None:
            payload = {{}}
        if not isinstance(payload, Mapping):
            raise ValueError("params.payload muss ein JSON-Objekt sein")
        return {{
            "limb": self.name,
            "operation": f"{{self.name}}.run",
            "status": "handled",
            "objective": objective,
            "payload_keys": sorted(str(k) for k in payload),
            "echo": dict(payload),
            "note": (
                "Accessory wurde durch die NIO Limb-Factory angelegt und verifiziert. "
                "Erweitere _run() bei Bedarf um domaenenspezifische Logik."
            ),
            "executed_at": utc_now_iso(),
        }}

    def execute_intent(self, intent: Mapping[str, Any]) -> dict[str, Any]:
        op = str(intent.get("operation") or "")
        params = dict(((intent.get("task") or {{}}).get("params")) or {{}})
        started = utc_now_iso()
        handler = self.handlers().get(op)
        if handler is None:
            return {{
                "protocol": "neu/result",
                "version": PROTOCOL_VERSION,
                "result_id": new_id("res"),
                "intent_id": str(intent.get("intent_id") or ""),
                "job_id": str(intent.get("job_id") or ""),
                "node_id": f"accessory.{{self.name}}",
                "timestamp": started,
                "status": "failed",
                "output": {{}},
                "error": {{
                    "code": ErrorCode.UNSUPPORTED_OP,
                    "message": f"Operation '{{op}}' wird von Accessory '{{self.name}}' nicht unterstuetzt.",
                    "hint": f"Erlaubt: {{sorted(self.handlers())}}",
                }},
                "duration_ms": 0,
            }}
        try:
            output = handler(params)
        except Exception as exc:
            return {{
                "protocol": "neu/result",
                "version": PROTOCOL_VERSION,
                "result_id": new_id("res"),
                "intent_id": str(intent.get("intent_id") or ""),
                "job_id": str(intent.get("job_id") or ""),
                "node_id": f"accessory.{{self.name}}",
                "timestamp": started,
                "status": "failed",
                "output": {{}},
                "error": {{
                    "code": ErrorCode.SCHEMA_INVALID,
                    "message": str(exc),
                    "hint": "Parameter pruefen.",
                }},
                "duration_ms": 0,
            }}
        return {{
            "protocol": "neu/result",
            "version": PROTOCOL_VERSION,
            "result_id": new_id("res"),
            "intent_id": str(intent.get("intent_id") or ""),
            "job_id": str(intent.get("job_id") or ""),
            "node_id": f"accessory.{{self.name}}",
            "timestamp": started,
            "status": "success",
            "output": output,
            "error": None,
            "duration_ms": 0,
        }}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    intent_path: str | None = None
    for idx, arg in enumerate(args):
        if arg == "--intent" and idx + 1 < len(args):
            intent_path = args[idx + 1]
    if not intent_path:
        sys.stderr.write("usage: --intent <path>\\n")
        return 3
    intent = json.loads(Path(intent_path).read_text(encoding="utf-8"))
    result = {class_name}().execute_intent(intent)
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


def _render_test_source(*, slug: str, class_name: str) -> str:
    return f'''"""Deterministische Verifikation fuer das erzeugte Accessory '{slug}'."""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path


def _load_module():
    path = Path(__file__).resolve().parent / "{slug}_limb.py"
    spec = importlib.util.spec_from_file_location("{slug}_limb", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Test{class_name}(unittest.TestCase):
    def test_ping_returns_success(self) -> None:
        mod = _load_module()
        res = mod.{class_name}().execute_intent({{"intent_id": "t1", "job_id": "j1", "operation": "{slug}.ping", "task": {{"params": {{}}}}}})
        self.assertEqual(res["protocol"], "neu/result")
        self.assertEqual(res["status"], "success")
        self.assertEqual(res["output"]["limb"], "{slug}")

    def test_run_returns_handled_payload(self) -> None:
        mod = _load_module()
        res = mod.{class_name}().execute_intent(
            {{"intent_id": "t2", "job_id": "j1", "operation": "{slug}.run", "task": {{"params": {{"objective": "probe", "payload": {{"k": "v"}}}}}}}}
        )
        self.assertEqual(res["status"], "success")
        self.assertEqual(res["output"]["status"], "handled")
        self.assertEqual(res["output"]["echo"], {{"k": "v"}})

    def test_unknown_operation_fails_closed(self) -> None:
        mod = _load_module()
        res = mod.{class_name}().execute_intent({{"intent_id": "t3", "job_id": "j1", "operation": "{slug}.nope", "task": {{"params": {{}}}}}})
        self.assertEqual(res["status"], "failed")


if __name__ == "__main__":
    unittest.main()
'''


class LimbFactory:
    """Erzeugt, prueft und verwaltet verifizierte Limb-Accessories unter ``workspace/limbs/``."""

    def __init__(
        self,
        repo_root: Path | None = None,
        accessories_dir: Path | None = None,
        workspace_dir: Path | None = None,
    ) -> None:
        self.repo_root = (repo_root or Path(__file__).resolve().parent.parent).resolve()
        self.workspace_root = Path(workspace_dir).resolve() if workspace_dir is not None else (self.repo_root / "workspace").resolve()
        self.accessories_dir = (accessories_dir or (self.workspace_root / "limbs")).resolve()
        # Sicherheitsinvariante: die Factory darf niemals in geschuetzte Kernpfade schreiben.
        self._assert_inside_workspace(self.accessories_dir)

    def _assert_inside_workspace(self, target: Path) -> None:
        ws = self.workspace_root
        try:
            target.resolve().relative_to(ws)
        except ValueError as exc:
            raise PermissionError(f"LimbFactory darf nur unter {ws} schreiben, nicht nach {target}") from exc

    @property
    def index_path(self) -> Path:
        return self.accessories_dir / ACCESSORIES_INDEX

    def load_accessories(self) -> dict[str, dict[str, Any]]:
        """Liest den Index aller erzeugten Accessories (leeres Dict falls nicht vorhanden)."""
        if not self.index_path.is_file():
            return {}
        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return dict(raw.get("accessories") or {}) if isinstance(raw, dict) else {}

    def _save_accessories(self, entries: Mapping[str, Mapping[str, Any]]) -> None:
        self.accessories_dir.mkdir(parents=True, exist_ok=True)
        payload = {"version": "1.0", "updated_at": utc_now_iso(), "accessories": dict(entries)}
        atomic_write_bytes(self.index_path, json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8"), fsync=True)

    def create_and_verify(
        self,
        objective: str,
        *,
        preferred_name: str | None = None,
        description: str | None = None,
        keywords: Sequence[str] | None = None,
        source: str = "orchestrator",
    ) -> CreatedAccessorySpec:
        """Erstellt ein neues Limb-Accessory, verifiziert es real und nimmt es in den Index auf."""
        slug = slugify_limb_name(objective, preferred_name)
        class_name = _camel_class_name(slug)
        desc = (description or f"Accessory fuer: {objective[:160]}").strip()
        kw = list(dict.fromkeys([slug, *(keywords or tokenize_objective(objective))]))[:16]

        self.accessories_dir.mkdir(parents=True, exist_ok=True)
        limb_path = self.accessories_dir / f"{slug}_limb.py"
        test_path = self.accessories_dir / f"test_{slug}_limb.py"
        manifest_path = self.accessories_dir / f"{slug}.accessory.json"

        rel_limb = self._rel(limb_path)
        rel_test = self._rel(test_path)
        rel_manifest = self._rel(manifest_path)

        limb_src = _render_limb_source(
            slug=slug,
            class_name=class_name,
            description=desc,
            keywords=kw,
            default_objective=objective[:400],
        )
        test_src = _render_test_source(slug=slug, class_name=class_name)
        atomic_write_bytes(limb_path, limb_src.encode("utf-8"), fsync=True)
        atomic_write_bytes(test_path, test_src.encode("utf-8"), fsync=True)

        registry_patch = {
            slug: {
                "entrypoint": rel_limb,
                "runtime": "python3",
                "version": "0.1.0",
                "phase": 9,
                "status": "active",
                "writes_files": False,
                "operations": [f"{slug}.ping", f"{slug}.run"],
                "description": desc,
                "env_allow": [],
            }
        }
        operations_patch = {
            f"{slug}.ping": {
                "phase": 9,
                "risk": "none",
                "requires_elevation": "none",
                "path_params": [],
                "implemented_by": [slug],
                "description": f"Lebenszeichen des Accessories '{slug}'.",
                "params": {},
            },
            f"{slug}.run": {
                "phase": 9,
                "risk": "read",
                "requires_elevation": "none",
                "path_params": [],
                "implemented_by": [slug],
                "description": desc,
                "params": {
                    "objective": "string (optional, Aufgabenbeschreibung)",
                    "payload": "objekt (optional, strukturierte Eingabedaten)",
                },
            },
        }

        verified, note = self._verify_accessory(slug, limb_path, test_path)

        manifest = {
            "limb_name": slug,
            "class_name": class_name,
            "version": "0.1.0",
            "operation": f"{slug}.run",
            "operations": [f"{slug}.ping", f"{slug}.run"],
            "entrypoint": rel_limb,
            "test_path": rel_test,
            "manifest_path": rel_manifest,
            "description": desc,
            "keywords": kw,
            "source": source,
            "verified": verified,
            "verification_note": note,
            "promotion_required": True,
            "registry_patch": registry_patch,
            "operations_patch": operations_patch,
            "created_at": utc_now_iso(),
        }
        atomic_write_bytes(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8"), fsync=True)

        if verified:
            entries = self.load_accessories()
            entries[slug] = manifest
            self._save_accessories(entries)

        return CreatedAccessorySpec(
            limb_name=slug,
            operation=f"{slug}.run",
            entrypoint=rel_limb,
            test_path=rel_test,
            manifest_path=rel_manifest,
            description=desc,
            verified=verified,
            verification_note=note,
            promotion_required=True,
            registry_patch=registry_patch,
            operations_patch=operations_patch,
        )

    def _verify_accessory(self, slug: str, limb_path: Path, test_path: Path) -> tuple[bool, str]:
        """Dreistufige Echt-Pruefung: Compile + Unit-Test + Subprozess-Ping-Smoke-Test."""
        try:
            py_compile.compile(str(limb_path), doraise=True)
            py_compile.compile(str(test_path), doraise=True)
        except py_compile.PyCompileError as exc:
            return False, f"compile_failed: {exc}"

        env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(self.repo_root), "PYTHONDONTWRITEBYTECODE": "1"}
        test_proc = subprocess.run(
            [sys.executable, str(test_path)],
            cwd=str(self.repo_root),
            env=env,
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_S,
            start_new_session=True,
            check=False,
        )
        if test_proc.returncode != 0:
            return False, f"unittest_failed: {(test_proc.stderr or test_proc.stdout)[-400:]}"

        with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=True) as tmp:
            json.dump(
                {"intent_id": new_id("int"), "job_id": new_id("job"), "operation": f"{slug}.ping", "task": {"params": {}}},
                tmp,
            )
            tmp.flush()
            smoke = subprocess.run(
                [sys.executable, str(limb_path), "--intent", tmp.name],
                cwd=str(self.repo_root),
                env=env,
                capture_output=True,
                text=True,
                timeout=_SUBPROCESS_TIMEOUT_S,
                start_new_session=True,
                check=False,
            )
        if smoke.returncode != 0:
            return False, f"smoke_failed_rc_{smoke.returncode}: {smoke.stderr[-300:]}"
        try:
            result = json.loads(smoke.stdout.strip())
        except ValueError as exc:
            return False, f"smoke_invalid_json: {exc}"
        if result.get("protocol") != "neu/result" or result.get("status") != "success":
            return False, f"smoke_unexpected_result: {str(result)[:240]}"
        return True, "compile=ok, unittest=ok, subprocess_ping=ok"

    def execute_accessory(
        self,
        slug: str,
        operation: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout_s: float = _SUBPROCESS_TIMEOUT_S,
    ) -> dict[str, Any]:
        """Fuehrt ein verifiziertes Accessory isoliert als Subprozess aus (neu/result)."""
        entries = self.load_accessories()
        entry = entries.get(slug)
        if not entry or not entry.get("verified"):
            raise FileNotFoundError(f"Verifiziertes Accessory '{slug}' nicht gefunden.")
        entrypoint = Path(str(entry["entrypoint"]))
        limb_path = entrypoint.resolve() if entrypoint.is_absolute() else (self.repo_root / entrypoint).resolve()
        self._assert_inside_workspace(limb_path)
        env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(self.repo_root), "PYTHONDONTWRITEBYTECODE": "1"}
        with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=True) as tmp:
            json.dump(
                {
                    "intent_id": new_id("int"),
                    "job_id": new_id("job"),
                    "operation": operation,
                    "task": {"params": dict(params or {})},
                },
                tmp,
            )
            tmp.flush()
            proc = subprocess.run(
                [sys.executable, str(limb_path), "--intent", tmp.name],
                cwd=str(self.repo_root),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                start_new_session=True,
                check=False,
            )
        if proc.returncode != 0:
            return {
                "protocol": "neu/result",
                "status": "failed",
                "output": {},
                "error": {"code": "E_LIMB_CRASH", "message": proc.stderr[-400:] or f"exit {proc.returncode}"},
            }
        return dict(json.loads(proc.stdout.strip()))

    def _rel(self, path: Path) -> str:
        resolved = path.resolve()
        try:
            return str(resolved.relative_to(self.repo_root)).replace("\\", "/")
        except ValueError:
            return str(resolved).replace("\\", "/")
