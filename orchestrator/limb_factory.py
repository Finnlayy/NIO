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
from core.accessory import build_accessory_intent
from core.atomic import atomic_write_bytes
from core.config import NeuConfig
from core.protocol import ErrorCode, Intent, ProtocolError, Result, new_id, utc_now_iso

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

import os
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

# Der Orchestrator setzt NEU_ROOT; sonst liegt die Wurzel oberhalb des Accessories.
_ENV_ROOT = os.environ.get("NEU_ROOT")
_REPO_ROOT = Path(_ENV_ROOT) if _ENV_ROOT else next(
    (p for p in Path(__file__).resolve().parents if (p / "core" / "protocol.py").is_file()), None
)
if _REPO_ROOT is not None and str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from core.accessory import accessory_operations  # noqa: E402
from core.config import NeuConfig  # noqa: E402
from core.protocol import PROTOCOL_VERSION, ErrorCode, utc_now_iso  # noqa: E402
from limbs.base import LimbBase, LimbContext, LimbError  # noqa: E402

LIMB_NAME = "{slug}"
LIMB_VERSION = "0.1.0"
LIMB_DESCRIPTION = {safe_desc}
LIMB_KEYWORDS = {safe_keywords}
DEFAULT_OBJECTIVE = {safe_objective}


class {class_name}(LimbBase):
    """Protokollkonformes Stdlib-Accessory fuer '{slug}.ping' und '{slug}.run'."""

    name = LIMB_NAME
    version = LIMB_VERSION
    description = LIMB_DESCRIPTION

    def __init__(self, config: NeuConfig | None = None) -> None:
        cfg = config or NeuConfig.load()
        super().__init__(cfg, accessory_operations(cfg, LIMB_NAME))

    def handlers(self) -> dict[str, Callable[[Mapping[str, Any], LimbContext], Mapping[str, Any]]]:
        return {{
            f"{{self.name}}.ping": self._ping,
            f"{{self.name}}.run": self._run,
        }}

    def _ping(self, params: Mapping[str, Any], ctx: LimbContext) -> dict[str, Any]:
        return {{
            "limb": self.name,
            "version": self.version,
            "operations": sorted(self.handlers()),
            "keywords": list(LIMB_KEYWORDS),
            "protocol": PROTOCOL_VERSION,
            "accessory": True,
        }}

    def _run(self, params: Mapping[str, Any], ctx: LimbContext) -> dict[str, Any]:
        objective = str(params.get("objective") or DEFAULT_OBJECTIVE).strip()
        payload = params.get("payload")
        if payload is None:
            payload = {{}}
        if not isinstance(payload, Mapping):
            raise LimbError(ErrorCode.SCHEMA_INVALID, "params.payload muss ein JSON-Objekt sein", hint="Parameter pruefen.")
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


if __name__ == "__main__":
    sys.exit({class_name}().main())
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


_MOD = _load_module()

from core.accessory import build_accessory_intent  # noqa: E402
from core.protocol import Intent, Result  # noqa: E402


class Test{class_name}(unittest.TestCase):
    def setUp(self) -> None:
        self.limb = _MOD.{class_name}()

    def _run(self, intent: Intent) -> dict:
        result = self.limb.execute(intent).to_dict()
        Result.from_dict(result, intent=intent)
        return result

    def test_ping_returns_success(self) -> None:
        res = self._run(build_accessory_intent(self.limb.config, "{slug}", "{slug}.ping"))
        self.assertEqual(res["protocol"], "neu/result")
        self.assertEqual(res["status"], "success")
        self.assertEqual(res["output"]["limb"], "{slug}")

    def test_run_returns_handled_payload(self) -> None:
        params = {{"objective": "probe", "payload": {{"k": "v"}}}}
        res = self._run(build_accessory_intent(self.limb.config, "{slug}", "{slug}.run", params))
        self.assertEqual(res["status"], "success")
        self.assertEqual(res["output"]["status"], "handled")
        self.assertEqual(res["output"]["echo"], {{"k": "v"}})

    def test_unknown_operation_fails_closed(self) -> None:
        raw = build_accessory_intent(self.limb.config, "{slug}", "{slug}.ping").to_dict()
        raw["task"]["operation"] = "{slug}.nope"
        res = self._run(Intent.from_dict(raw))
        self.assertEqual(res["status"], "rejected")


if __name__ == "__main__":
    unittest.main()
'''


def _crash_result(intent: Intent, code: str, message: str) -> dict[str, Any]:
    """Protokollkonformes Fehler-Result, wenn das Accessory kein gueltiges liefert."""
    now = utc_now_iso()
    return Result(
        result_id=new_id("res"),
        intent_id=intent.intent_id,
        trace_id=intent.trace_id,
        job_id=intent.job_id,
        iteration=intent.iteration,
        status="failed",
        operation=intent.operation,
        limb_name=intent.target_limb,
        started_at=now,
        finished_at=now,
        error={"code": code, "message": message[:16000], "hint": ""},
    ).to_dict()


class LimbFactory:
    """Erzeugt, prueft und verwaltet verifizierte Limb-Accessories unter ``workspace/limbs/``."""

    def __init__(
        self,
        repo_root: Path | None = None,
        accessories_dir: Path | None = None,
        workspace_dir: Path | None = None,
        config: NeuConfig | None = None,
    ) -> None:
        self.repo_root = (repo_root or (config.repo_root if config else None) or Path(__file__).resolve().parent.parent).resolve()
        if workspace_dir is None and config is not None:
            workspace_dir = Path(config.workspace_dir)
        self.workspace_root = Path(workspace_dir).resolve() if workspace_dir is not None else (self.repo_root / "workspace").resolve()
        self.accessories_dir = (accessories_dir or (self.workspace_root / "limbs")).resolve()
        # Sicherheitsinvariante: die Factory darf niemals in geschuetzte Kernpfade schreiben.
        self._assert_inside_workspace(self.accessories_dir)
        self.config = config or NeuConfig.load(self.repo_root, workspace_dir=self.workspace_root)

    def _subprocess_env(self, runtime_dir: str) -> dict[str, str]:
        """Isolierte Umgebung: LimbBase legt seine Laufzeitordner nur im Temp-Verzeichnis an."""
        return {
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": str(self.repo_root),
            "NEU_ROOT": str(self.repo_root),
            "PYTHONDONTWRITEBYTECODE": "1",
            "NEU_RUNTIME_DIR": runtime_dir,
            "NEU_WORKSPACE_DIR": str(self.workspace_root),
        }

    def _run_subprocess(self, limb_path: Path, intent: Intent, timeout_s: float) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory(prefix="nio-accessory-") as tmp:
            intent_path = Path(tmp) / "intent.json"
            intent_path.write_text(intent.to_json(indent=None), encoding="utf-8")
            return subprocess.run(
                [sys.executable, str(limb_path), "--intent", str(intent_path)],
                cwd=str(self.repo_root),
                env=self._subprocess_env(str(Path(tmp) / "runtime")),
                capture_output=True,
                text=True,
                timeout=timeout_s,
                start_new_session=True,
                check=False,
            )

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

        try:
            with tempfile.TemporaryDirectory(prefix="nio-accessory-test-") as tmp:
                test_proc = subprocess.run(
                    [sys.executable, str(test_path)],
                    cwd=str(self.repo_root),
                    env=self._subprocess_env(str(Path(tmp) / "runtime")),
                    capture_output=True,
                    text=True,
                    timeout=_SUBPROCESS_TIMEOUT_S,
                    start_new_session=True,
                    check=False,
                )
            if test_proc.returncode != 0:
                return False, f"unittest_failed: {(test_proc.stderr or test_proc.stdout)[-400:]}"

            intent = build_accessory_intent(self.config, slug, f"{slug}.ping")
            smoke = self._run_subprocess(limb_path, intent, _SUBPROCESS_TIMEOUT_S)
            if smoke.returncode != 0:
                return False, f"smoke_failed_rc_{smoke.returncode}: {smoke.stderr[-300:]}"
            result = Result.from_json(smoke.stdout.strip(), intent=intent)
        except subprocess.TimeoutExpired:
            return False, "timeout: Verifikation hat das Zeitbudget ueberschritten"
        except ProtocolError as exc:
            return False, f"protocol_invalid: {exc}"
        if not result.ok:
            return False, f"smoke_unexpected_result: {result.status} {result.error}"
        return True, "compile=ok, unittest=ok, subprocess_ping=ok, protocol=ok"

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
        intent = build_accessory_intent(self.config, slug, operation, params)
        proc = self._run_subprocess(limb_path, intent, timeout_s)
        if proc.returncode != 0:
            return _crash_result(intent, ErrorCode.LIMB_CRASH, proc.stderr[-400:] or f"exit {proc.returncode}")
        try:
            return Result.from_json(proc.stdout.strip(), intent=intent).to_dict()
        except ProtocolError as exc:
            return _crash_result(intent, ErrorCode.SCHEMA_INVALID, str(exc))

    def _rel(self, path: Path) -> str:
        resolved = path.resolve()
        try:
            return str(resolved.relative_to(self.repo_root)).replace("\\", "/")
        except ValueError:
            return str(resolved).replace("\\", "/")
