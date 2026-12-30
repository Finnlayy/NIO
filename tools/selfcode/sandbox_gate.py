#!/usr/bin/env python3
"""E.D.I.T.H. -- Sandbox-Gate (Ring-1, primaerer Verifikations-Kernel, Direktive v8.3 Abschnitt 2.2).

Prueft den **committeten** Stand eines Worker-Worktrees, bevor der Dispatcher ihn mergt::

    python3 tools/selfcode/sandbox_gate.py --worktree <dir> --run-id <id> --live-repo <dir>

Vertrag mit dem Dispatcher (``orchestrator/kanban/dispatcher.py::run_sandbox_gate``):

* Exit ``0`` = gruen, ``1`` = rot (Code, Policy oder Vorbereitung), ``2`` = ungueltiger Aufruf.
* Genau **eine** JSON-Zeile auf stdout (der Report); Fortschritt nur auf stderr.
* Report: ``passed`` (bool), ``failed_stage`` (``policy|compile|unittest|smoke|null``), ``error`` (str|null).
  Der Dispatcher unterscheidet: ``failed_stage`` compile/unittest/smoke ohne ``error`` -> Retry;
  Policy, ``error`` gesetzt, Exit 2, Absturz oder Timeout -> Task parken (Mensch).

Stufen -- alle in einer Kopie unter ``tempfile``, nie im Worktree und nie im Live-Repo:

1. **Policy**: Was aendert der Branch gegenueber dem Merge-Base mit dem Live-HEAD? Treffer auf
   ``tests/*``, ``tools/selfcode/*``, ``human_only_globs`` oder ``denied_globs`` (aus der
   Live-``neu.config.json``) machen rot. *Regel von Finn:* Die Tests kommen aus dem Live-Repo,
   nie aus dem Worktree des Workers -- ein Worker aendert nie das, was ihn prueft (Anti-Reward-Hacking).
2. **Vorbereitung**: ``git archive HEAD`` des Worktrees in die Kopie; ``tests/`` wird aus dem Live-Repo
   ueberblendet. Uncommittetes wird nicht geprueft (der Dispatcher weist es vorher ab).
3. **Compile**: ``compileall`` ueber die Kopie -- Syntax ohne Import, ohne Nebeneffekt im Repo.
4. **Unittest**: ``unittest discover`` in der Kopie, mit ``-W error::ResourceWarning`` wie ``make test-core``.
5. **Smoke**: ``orchestrator --quiet status`` startet in der Kopie (nur wenn es ``orchestrator/`` gibt).

Das Gate importiert nichts aus dem Worktree (dort ist der Code ungeprueft) und schreibt nur in die
Kopie sowie -- best effort und erst nach der Entscheidung -- in das Nexus-Ledger unter
``<live-repo>/runtime/`` (``ledger/execution.jsonl`` + ``system.log``).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from dataclasses import asdict, dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

if __package__ in (None, ""):  # Skript-Aufruf durch den Dispatcher: Geschwistermodul direkt laden
    from nexus import Ledger  # type: ignore[import-not-found]
else:  # Import als Paket (Tests, Tooling)
    from .nexus import Ledger

GATE_NAME = "E.D.I.T.H."
GATE_VERSION = "8.3"

EXIT_GREEN = 0
EXIT_RED = 1
EXIT_USAGE = 2

#: Gesamtbudget in Sekunden; der Dispatcher killt bei 120 s. Die volle Suite braucht etwa 55 s.
DEFAULT_BUDGET_S = 110.0
GIT_TIMEOUT_S = 30.0

STAGE_POLICY = "policy"
STAGE_COMPILE = "compile"
STAGE_UNITTEST = "unittest"
STAGE_SMOKE = "smoke"
STAGES = (STAGE_POLICY, STAGE_COMPILE, STAGE_UNITTEST, STAGE_SMOKE)

#: Immer geschuetzt, unabhaengig von der Konfiguration: die Pruefung themselves.
POLICY_ALWAYS_PROTECTED: tuple[str, ...] = ("tests/*", "tools/selfcode/*")

#: Duplikat der Defaults aus ``core/config.py`` -- bewusst, das Gate importiert kein Repo-Modul.
DEFAULT_HUMAN_ONLY_GLOBS: tuple[str, ...] = (
    "neu.config.json",
    "core/policy.py",
    "core/config.py",
    "core/kernel.py",
    "orchestrator/runner.py",
    "orchestrator/planner.py",
    "orchestrator/kanban/sandbox.py",
    "limbs/container.py",
    "limbs/registry.json",
    "protocol/operations.json",
    "prompts/core/kernel_system.md",
    ".git/*",
    ".github/*",
)
DEFAULT_DENIED_GLOBS: tuple[str, ...] = (
    ".git/*",
    ".github/*",
    "runtime/*",
    "node_modules/*",
    "dist/*",
    "frontend/.next/*",
    "*.bak",
    "*.log",
)

#: Verzeichnisse, die ``compileall`` ueberspringt (Fremdcode, Build-Artefakte, Laufzeit).
COMPILE_EXCLUDE = (
    r"(^|/)(node_modules|\.git|\.mypy_cache|\.ruff_cache|\.pytest_cache|\.tox|\.venv|__pycache__|"
    r"frontend|runtime|workspace|rust|docker|graphify-out|obsidian_vault)(/|$)"
)

_OVERLAY_IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc")
_UNITTEST_TAIL_LINES = 40

_RE_RAN = re.compile(r"^Ran (\d+) tests? in ([\d.]+)s", re.MULTILINE)
_RE_FINAL = re.compile(r"^(OK|FAILED)\s*(?:\(([^)]*)\))?\s*$", re.MULTILINE)
_RE_COUNT = re.compile(r"(failures|errors|skipped)=(\d+)")


# --------------------------------------------------------------------------- Datenstrukturen
@dataclass
class StageResult:
    """Ergebnis einer Stufe. ``status``: passed | failed | skipped."""

    name: str
    status: str
    duration_s: float = 0.0
    exit_code: int | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Report:
    """Der Report als genau eine JSON-Zeile. Die ersten drei Felder sind der Dispatcher-Vertrag."""

    passed: bool
    failed_stage: str | None
    error: str | None
    run_id: str
    gate: str = GATE_NAME
    gate_version: str = GATE_VERSION
    worktree_head: str | None = None
    live_head: str | None = None
    merge_base: str | None = None
    changed_files: list[str] = field(default_factory=list)
    stages: dict[str, StageResult] = field(default_factory=dict)
    duration_s: float = 0.0
    budget_s: float = DEFAULT_BUDGET_S

    def line(self) -> str:
        data = self.to_dict()
        return json.dumps(data, ensure_ascii=False, sort_keys=True, default=str)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["stages"] = {name: stage.to_dict() for name, stage in self.stages.items()}
        return data


class GateUsageError(Exception):
    """Ungueltiger Aufruf (Exit 2): Live-Repo fehlt oder ist kein Git-Checkout."""


class GatePreparationError(Exception):
    """Vorbereitung gescheitert (Exit 1 ohne Stufe): Worktree kein Git, ``git archive`` rot."""


class _Budget:
    """Restbudget gegenueber dem Start; Stufen bekommen hoechstens den Rest."""

    def __init__(self, budget_s: float) -> None:
        self.deadline = time.monotonic() + budget_s

    def remaining(self) -> float:
        return max(0.05, self.deadline - time.monotonic())


# --------------------------------------------------------------------------- Hilfsfunktionen
def run_git(cwd: Path, *args: str, timeout: float = GIT_TIMEOUT_S) -> tuple[int, str, str]:
    """``git -C cwd args`` -- liefert (exit, stdout, stderr)."""
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def git_head(path: Path) -> str | None:
    """Commit-Hash von HEAD oder ``None``, wenn ``path`` kein Git-Checkout ist."""
    try:
        rc, out, _ = run_git(path, "rev-parse", "--verify", "HEAD")
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.strip() if rc == 0 and out.strip() else None


def load_globs(live_repo: Path) -> tuple[list[str], list[str]]:
    """``human_only_globs`` und ``denied_globs`` aus der Live-``neu.config.json`` (sonst Defaults)."""
    human_only = list(DEFAULT_HUMAN_ONLY_GLOBS)
    denied = list(DEFAULT_DENIED_GLOBS)
    config_file = live_repo / "neu.config.json"
    if config_file.is_file():
        try:
            raw = json.loads(config_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        if isinstance(raw, dict):
            for key, target in (("human_only_globs", human_only), ("denied_globs", denied)):
                value = raw.get(key)
                if isinstance(value, list) and all(isinstance(item, str) for item in value):
                    target[:] = value
    return human_only, denied


def fnmatch_any(rel_path: str, globs: list[str] | tuple[str, ...]) -> str | None:
    """Erstes Muster, das auf ``rel_path`` passt (fnmatch wie ``core/policy.py``), sonst ``None``."""
    normalized = rel_path.replace(os.sep, "/").lstrip("./")
    for pattern in globs:
        if fnmatchcase(normalized, pattern):
            return pattern
    return None


def policy_violations(changed_files: list[str], human_only: list[str], denied: list[str]) -> list[dict[str, str]]:
    """Alle geaenderten Pfade, die das Gate policy-rot machen, mit begruendendem Muster."""
    violations: list[dict[str, str]] = []
    for rel in changed_files:
        pattern = fnmatch_any(rel, POLICY_ALWAYS_PROTECTED)
        reason = "always_protected"
        if pattern is None:
            pattern = fnmatch_any(rel, human_only)
            reason = "human_only"
        if pattern is None:
            pattern = fnmatch_any(rel, denied)
            reason = "denied"
        if pattern is not None:
            violations.append({"path": rel, "pattern": pattern, "reason": reason})
    return violations


def changed_paths(worktree: Path, base: str, head: str) -> list[str]:
    """Pfade, die der Branch gegenueber ``base`` aendert (Repo-relativ, ``/``-Separator)."""
    rc, out, err = run_git(worktree, "diff", "--name-only", "--no-renames", base, head)
    if rc != 0:
        raise GatePreparationError(f"git diff failed: {err.strip() or out.strip()}")
    return sorted({line.strip().replace(os.sep, "/") for line in out.splitlines() if line.strip()})


def _safe_extract(archive: Path, dest: Path) -> int:
    """Entpackt ``git archive`` ohne Symlinks/Links und ohne Pfade ausserhalb von ``dest``.

    Liefert die Zahl der uebersprungenen Mitglieder (alles, was weder Datei noch Verzeichnis ist).
    """
    skipped = 0
    with tarfile.open(archive, "r:") as tar:
        for member in tar.getmembers():
            rel = Path(member.name)
            if rel.is_absolute() or ".." in rel.parts or not member.name:
                skipped += 1
                continue
            target = dest / rel
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                source = tar.extractfile(member)
                if source is None:
                    skipped += 1
                    continue
                with source, target.open("wb") as handle:
                    shutil.copyfileobj(source, handle)
                os.chmod(target, member.mode & 0o777)
            else:
                skipped += 1  # Symlinks, Submodule, Sockets: nicht in die Kopie
    return skipped


def export_worktree(worktree: Path, dest: Path) -> int:
    """``git archive HEAD`` des Worktrees nach ``dest``. Liefert die Zahl uebersprungener Mitglieder."""
    with tempfile.NamedTemporaryFile(suffix=".tar", delete=False) as handle:
        archive = Path(handle.name)
    try:
        proc = subprocess.run(
            ["git", "-C", str(worktree), "archive", "--format=tar", "-o", str(archive), "HEAD"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_TIMEOUT_S,
            check=False,
        )
        if proc.returncode != 0:
            raise GatePreparationError(f"git archive failed: {(proc.stderr or proc.stdout).strip()[-400:]}")
        return _safe_extract(archive, dest)
    finally:
        archive.unlink(missing_ok=True)


def overlay_tests(live_repo: Path, sandbox: Path) -> None:
    """``tests/`` der Kopie durch das Live-``tests/`` ersetzen -- Regel von Finn."""
    live_tests = live_repo / "tests"
    if not live_tests.is_dir():
        return
    target = sandbox / "tests"
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(live_tests, target, ignore=_OVERLAY_IGNORE)


def _run(
    argv: list[str],
    *,
    cwd: Path,
    timeout: float,
    env: dict[str, str] | None = None,
) -> tuple[int | None, str, str, bool]:
    """Subprozess mit Timeout; liefert (exit|None, stdout, stderr, timed_out)."""
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return None, out, err, True
    return proc.returncode, proc.stdout, proc.stderr, False


def parse_unittest(output: str) -> dict[str, Any]:
    """Zusammenfassung aus der unittest-Ausgabe: Anzahl, OK/FAILED, Fehler-/Skip-Zaehler, Schwanz."""
    counts = {"failures": 0, "errors": 0, "skipped": 0}
    for line in output.splitlines():
        for key, value in _RE_COUNT.findall(line):
            counts[key] = int(value)
    ran = _RE_RAN.search(output)
    finals = _RE_FINAL.findall(output)
    verdict = finals[-1][0] if finals else None
    tail = [line for line in output.splitlines() if line.strip()][-_UNITTEST_TAIL_LINES:]
    return {
        "ran": int(ran.group(1)) if ran else 0,
        "verdict": verdict,
        **counts,
        "tail": tail,
    }


def _tail(text: str, lines: int = 15) -> list[str]:
    return [line for line in text.splitlines() if line.strip()][-lines:]


#: Nur diese Variablen (und ``LC_*``) erreichen den geprueften Code. Der Dispatcher ruft das Gate aus dem
#: laufenden Dienst auf: ``NEU_ROOT`` und ``NIO_*`` lenkten die Tests sonst auf das echte System, und
#: Schluessel landeten in ungeprueftem Code.
ENV_ALLOW: frozenset[str] = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LANGUAGE", "TZ", "TMPDIR", "TEMP", "TMP", "VIRTUAL_ENV",
    "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL",
})


def subprocess_env(python: str | None = None) -> dict[str, str]:
    """Umgebung der Stufen: nur ``ENV_ALLOW``, plus Git-Identitaet und Nested-Gate-Markierung.

    Die Git-Identitaet fehlt in Diensten oft; Tests mit echten Temp-Repos scheitern sonst aus
    Umgebungsgruenden rot. Vorhandene Werte werden nie ueberschrieben.
    """
    env = {name: value for name, value in os.environ.items() if name in ENV_ALLOW or name.startswith("LC_")}
    env.setdefault("GIT_AUTHOR_NAME", "nio-gate")
    env.setdefault("GIT_AUTHOR_EMAIL", "gate@nio.invalid")
    env.setdefault("GIT_COMMITTER_NAME", "nio-gate")
    env.setdefault("GIT_COMMITTER_EMAIL", "gate@nio.invalid")
    # Tests des Gates selbst lassen wir im Gate weg: sonst prueft das Gate sich selbst rekursiv.
    env["NIO_GATE_IN_GATE"] = "1"
    if python:
        env["NIO_GATE_PYTHON"] = python
    return env


# --------------------------------------------------------------------------- Stufen
def compile_stage(sandbox: Path, *, python: str, timeout: float, env: dict[str, str]) -> StageResult:
    """``compileall -q`` ueber die Kopie: Syntaxfehler machen rot, ohne etwas zu importieren."""
    started = time.monotonic()
    argv = [python, "-m", "compileall", "-q", "-x", COMPILE_EXCLUDE, str(sandbox)]
    code, out, err, timed_out = _run(argv, cwd=sandbox, timeout=timeout, env=env)
    duration = time.monotonic() - started
    if timed_out:
        return StageResult(STAGE_COMPILE, "failed", duration, None, {"timeout": True})
    if code != 0:
        return StageResult(STAGE_COMPILE, "failed", duration, code, {"tail": _tail(err or out)})
    return StageResult(STAGE_COMPILE, "passed", duration, code, {"files": sum(1 for _ in sandbox.rglob("*.py"))})


def unittest_stage(sandbox: Path, *, python: str, timeout: float, env: dict[str, str], tests: list[str]) -> StageResult:
    """``unittest discover`` (oder explizite Ziele) in der Kopie. Null Tests gelten als rot."""
    started = time.monotonic()
    live_style = ["discover", "-s", "tests", "-t", ".", "-q"] if not tests else [*tests, "-q"]
    argv = [python, "-W", "error::ResourceWarning", "-m", "unittest", *live_style]
    code, out, err, timed_out = _run(argv, cwd=sandbox, timeout=timeout, env=env)
    duration = time.monotonic() - started
    if timed_out:
        return StageResult(STAGE_UNITTEST, "failed", duration, None, {"timeout": True, "tail": _tail(err or out)})
    summary = parse_unittest(err + "\n" + out)
    detail = dict(summary)
    if code != 0 or summary["ran"] == 0:
        detail["error"] = "0 Tests gelaufen" if summary["ran"] == 0 else f"exit {code}"
        return StageResult(STAGE_UNITTEST, "failed", duration, code, detail)
    detail.pop("tail", None)
    return StageResult(STAGE_UNITTEST, "passed", duration, code, detail)


def smoke_stage(sandbox: Path, *, python: str, timeout: float, env: dict[str, str]) -> StageResult:
    """Orchestrator in der Kopie starten: ein Kern, der nicht mehr bootet, ist rot."""
    started = time.monotonic()
    if not (sandbox / "orchestrator" / "__main__.py").is_file():
        return StageResult(STAGE_SMOKE, "skipped", 0.0, None, {"reason": "kein orchestrator/-Paket in der Kopie"})
    code, out, err, timed_out = _run([python, "-m", "orchestrator", "--quiet", "status"], cwd=sandbox, timeout=timeout, env=env)
    duration = time.monotonic() - started
    if timed_out:
        return StageResult(STAGE_SMOKE, "failed", duration, None, {"timeout": True})
    if code != 0:
        return StageResult(STAGE_SMOKE, "failed", duration, code, {"tail": _tail(err or out)})
    return StageResult(STAGE_SMOKE, "passed", duration, code, {})


# --------------------------------------------------------------------------- Ablauf
def run_gate(
    worktree: Path,
    run_id: str,
    live_repo: Path,
    *,
    budget_s: float = DEFAULT_BUDGET_S,
    python: str | None = None,
    tests: list[str] | None = None,
    sandbox_root: Path | None = None,
    ledger_root: Path | None = None,
) -> tuple[int, Report]:
    """Prueft den Worktree und liefert ``(exit_code, report)``. Nebenwirkung: Ledger-Eintrag."""
    interpreter = python or sys.executable
    worktree = Path(worktree).resolve()
    live_repo = Path(live_repo).resolve()
    started = time.monotonic()
    budget = _Budget(budget_s)

    if not live_repo.is_dir() or git_head(live_repo) is None:
        raise GateUsageError(f"Live-Repo nicht gefunden oder kein Git-Checkout: {live_repo}")
    if not worktree.is_dir():
        raise GateUsageError(f"Worktree nicht gefunden: {worktree}")

    report = Report(passed=False, failed_stage=None, error=None, run_id=run_id, budget_s=budget_s)
    report.live_head = git_head(live_repo)
    report.worktree_head = git_head(worktree)

    sandbox: Path | None = None
    exit_code = EXIT_RED
    try:
        if report.worktree_head is None:
            raise GatePreparationError(f"Worktree ist kein Git-Checkout: {worktree}")
        rc, out, _ = run_git(worktree, "merge-base", report.live_head or "HEAD", report.worktree_head)
        report.merge_base = out.strip() if rc == 0 and out.strip() else report.live_head

        # 1) Policy -- vor jeder Kopie: Geschuetztes wird gar nicht erst geprueft, sondern gemeldet.
        policy_started = time.monotonic()
        report.changed_files = changed_paths(worktree, report.merge_base or report.live_head or "HEAD", report.worktree_head)
        human_only, denied = load_globs(live_repo)
        violations = policy_violations(report.changed_files, human_only, denied)
        policy_detail: dict[str, Any] = {"changed": len(report.changed_files), "violations": violations}
        report.stages[STAGE_POLICY] = StageResult(
            STAGE_POLICY, "failed" if violations else "passed", time.monotonic() - policy_started, None, policy_detail
        )
        if violations:
            report.failed_stage = STAGE_POLICY
            report.error = None  # Policy-Rot ist eine Entscheidung, kein Fehler -> Dispatcher parkt den Task
            return _finish(exit_code, report, started, None, live_repo, ledger_root)

        # 2) Vorbereitung: Kopie aus git archive, tests/ aus dem Live-Repo.
        env = subprocess_env(interpreter)
        if sandbox_root is not None:
            sandbox_root.mkdir(parents=True, exist_ok=True)
        sandbox = Path(tempfile.mkdtemp(prefix=f"nio-gate-{_slug(run_id)}-", dir=sandbox_root))
        skipped = export_worktree(worktree, sandbox)
        overlay_tests(live_repo, sandbox)
        report.stages["prepare"] = StageResult("prepare", "passed", 0.0, None, {"skipped_members": skipped})

        # 3) Compile.
        compile_result = compile_stage(sandbox, python=interpreter, timeout=budget.remaining(), env=env)
        report.stages[STAGE_COMPILE] = compile_result
        if compile_result.status != "passed":
            report.failed_stage = STAGE_COMPILE
            if compile_result.detail.get("timeout"):
                report.error = "Budget erschöpft in 'compile'"
            return _finish(exit_code, report, started, sandbox, live_repo, ledger_root)

        # 4) Unittest.
        unittest_result = unittest_stage(
            sandbox, python=interpreter, timeout=budget.remaining(), env=env, tests=list(tests or [])
        )
        report.stages[STAGE_UNITTEST] = unittest_result
        if unittest_result.status != "passed":
            report.failed_stage = STAGE_UNITTEST
            if unittest_result.detail.get("timeout"):
                report.error = "Budget erschöpft in 'unittest'"
            return _finish(exit_code, report, started, sandbox, live_repo, ledger_root)

        # 5) Smoke.
        smoke_result = smoke_stage(sandbox, python=interpreter, timeout=min(budget.remaining(), 30.0), env=env)
        report.stages[STAGE_SMOKE] = smoke_result
        if smoke_result.status == "failed":
            report.failed_stage = STAGE_SMOKE
            if smoke_result.detail.get("timeout"):
                report.error = "Budget erschöpft in 'smoke'"
            return _finish(exit_code, report, started, sandbox, live_repo, ledger_root)

        report.passed = True
        exit_code = EXIT_GREEN
        return _finish(exit_code, report, started, sandbox, live_repo, ledger_root)
    except GatePreparationError as exc:
        report.error = str(exc)
        report.failed_stage = None
        return _finish(EXIT_RED, report, started, sandbox, live_repo, ledger_root)
    except Exception as exc:  # das Gate meldet jeden unerwarteten Fehler als Report, nie als Traceback
        report.error = f"{type(exc).__name__}: {exc}"
        report.failed_stage = None
        return _finish(EXIT_RED, report, started, sandbox, live_repo, ledger_root)


def _slug(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", value)[:40] or "run"


def _finish(
    exit_code: int,
    report: Report,
    started: float,
    sandbox: Path | None,
    live_repo: Path,
    ledger_root: Path | None,
) -> tuple[int, Report]:
    """Aufraeumen (GREEN-Regel: Auto-Cleanup), Ledger-Eintrag best effort, Report vervollstaendigen."""
    report.duration_s = round(time.monotonic() - started, 3)
    if sandbox is not None:
        shutil.rmtree(sandbox, ignore_errors=True)
    tier = "RED" if report.failed_stage == STAGE_POLICY else "YELLOW"
    root = ledger_root or _default_ledger_root(live_repo)
    with contextlib.suppress(Exception):  # Telemetrie darf das Urteil nie aendern
        Ledger(root).append(
            "VERIFY",
            job_id=report.run_id,
            noir_risk_tier=tier,
            verifier_kernel=GATE_NAME,
            verification_exit_code=exit_code,
            paths=report.changed_files,
            post_patch_sha256={"worktree_head": report.worktree_head or "", "live_head": report.live_head or ""},
            detail={
                "passed": report.passed,
                "failed_stage": report.failed_stage,
                "error": report.error,
                "merge_base": report.merge_base,
                "duration_s": report.duration_s,
                "unittest": report.stages[STAGE_UNITTEST].detail if STAGE_UNITTEST in report.stages else None,
            },
        )
    return exit_code, report


def _default_ledger_root(live_repo: Path) -> Path:
    override = os.environ.get("NIO_GATE_RUNTIME_DIR", "").strip()
    return Path(override) if override else live_repo / "runtime"


# --------------------------------------------------------------------------- CLI
class _Parser(argparse.ArgumentParser):
    """Argumente; auch ein Nutzungsfehler druckt genau eine JSON-Zeile (Exit 2)."""

    def error(self, message: str) -> None:  # type: ignore[override]
        report = Report(passed=False, failed_stage=None, error=f"Nutzungsfehler: {message}", run_id="-")
        sys.stdout.write(report.line() + "\n")
        self.exit(EXIT_USAGE)


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="sandbox_gate.py", description="E.D.I.T.H. Sandbox-Gate: prueft einen Worker-Worktree vor dem Merge.")
    parser.add_argument("--worktree", required=True, help="Git-Worktree des Workers (es wird HEAD geprueft, nicht das Arbeitsverzeichnis)")
    parser.add_argument("--run-id", required=True, help="Kanban-Run-ID (fuer Report und Ledger)")
    parser.add_argument("--live-repo", required=True, help="Ziel-Checkout (Live-Repo): Quelle von tests/, neuropolicy und Merge-Ziel")
    parser.add_argument(
        "--budget-s",
        "--timeout",
        dest="budget_s",
        type=float,
        default=DEFAULT_BUDGET_S,
        help=f"Gesamtbudget in Sekunden (Default {DEFAULT_BUDGET_S:g}); --timeout ist der Dispatcher-Alias",
    )
    parser.add_argument("--python", default=None, help="Interpreter fuer die Stufen (Default: dieser)")
    parser.add_argument("--tests", default="", help="Komma-getrennte unittest-Ziele statt 'discover' (z. B. tests.test_policy)")
    parser.add_argument("--sandbox-root", default=None, help="Verzeichnis fuer die Kopie (Default: System-Temp)")
    parser.add_argument("--runtime-dir", default=None, help="Ledger-Wurzel (Default: <live-repo>/runtime, env NIO_GATE_RUNTIME_DIR)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    tests = [item.strip() for item in args.tests.split(",") if item.strip()]
    worktree = Path(args.worktree)
    live_repo = Path(args.live_repo)
    try:
        exit_code, report = run_gate(
            worktree,
            args.run_id,
            live_repo,
            budget_s=max(0.1, args.budget_s),
            python=args.python,
            tests=tests,
            sandbox_root=Path(args.sandbox_root) if args.sandbox_root else None,
            ledger_root=Path(args.runtime_dir) if args.runtime_dir else None,
        )
    except GateUsageError as exc:
        report = Report(passed=False, failed_stage=None, error=str(exc), run_id=args.run_id)
        exit_code = EXIT_USAGE
    sys.stdout.write(report.line() + "\n")
    sys.stdout.flush()
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
