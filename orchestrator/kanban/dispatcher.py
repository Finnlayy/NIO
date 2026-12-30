from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from orchestrator.secret_manager import llm_worker_environment, secret_environment

from .breaker import CircuitBreaker
from .bus import HeartbeatStore, LockManager, TokenStore
from .config import KanbanConfig
from .decomposer import Decomposer
from .models import REPAIR_SKILL, KanbanEvent, KanbanTask, TaskStatus, Worker, WorkerStatus, new_id
from .redact import redact_text, secret_values
from .sandbox import SandboxRunner, SandboxSpec
from .soul import parse_soul, uses_kanban_tools
from .store import KanbanStore
from .sync import sync_back
from .vault import ObsidianVault

if TYPE_CHECKING:
    from .service import KanbanService

__all__ = ["Dispatcher", "GateDecision", "TickReport"]


@dataclass
class TickReport:
    decomposed: int = 0
    promoted: int = 0
    rolled_up: int = 0
    assigned: int = 0
    spawned: int = 0


@dataclass(frozen=True)
class GateDecision:
    """Ergebnis von Gate und Merge eines Worker-Branches.

    ``merged``: Gate gruen, Branch ist im Zielzweig.
    ``rejected``: der Code ist rot (Test/Compile/Smoke, Merge-Konflikt, Uncommittetes) -> Retry.
    ``parked``: Umgebung oder Policy verhindert die Pruefung -> Task blockiert, kein Retry.
    """

    kind: str
    reason: str = ""


class Dispatcher:
    def __init__(
        self,
        *,
        store: KanbanStore,
        service: KanbanService,
        locks: LockManager,
        heartbeats: HeartbeatStore,
        tokens: TokenStore,
        sandbox: SandboxRunner,
        breaker: CircuitBreaker,
        vault: ObsidianVault,
        decomposer: Decomposer,
        config: KanbanConfig,
        owner_id: str,
    ) -> None:
        self.store = store
        self.service = service
        self.locks = locks
        self.heartbeats = heartbeats
        self.tokens = tokens
        self.sandbox = sandbox
        self.breaker = breaker
        self.vault = vault
        self.decomposer = decomposer
        self.config = config
        self.owner_id = owner_id
        self.log = logging.getLogger(__name__)
        self._active: dict[str, asyncio.Task[Any]] = {}
        # Merges in dasselbe Repo laufen nacheinander (max_concurrent > 1).
        self._merge_locks: dict[str, asyncio.Lock] = {}

    async def tick(self, wait: bool = False) -> TickReport:
        report = TickReport()

        if self.config.stop_file.exists():
            for task_id in list(self._active):
                await self.cancel(task_id)
            return report

        # 1. Triage
        triage_tasks = await self.store.list_tasks(status=TaskStatus.TRIAGE)
        for task in triage_tasks:
            children_specs = await self.decomposer.decompose(task)
            children: list[KanbanTask] = []

            for _i, spec in enumerate(children_specs):
                deps = [children[dep_i].id for dep_i in spec.depends_on if dep_i < len(children)]
                if not deps:
                    deps = list(task.dependencies)

                child = KanbanTask(
                    id=new_id("t"),
                    title=spec.title,
                    description=spec.description,
                    status=TaskStatus.BACKLOG,
                    board_id=task.board_id,
                    parent_id=task.id,
                    required_skills=spec.required_skills,
                    dependencies=deps,
                )
                children.append(child)

            await self.store.apply_decomposition(task.id, children)
            await self.service.ledger.append(actor="system", action="task.decomposed", category="task", subject=task.id,
                                              payload={"children": [c.id for c in children]})
            report.decomposed += 1

        # 2. Promote
        promotable = await self.store.promotable_tasks()
        for task in promotable:
            cas_res = await self.store.cas_task(task.id, TaskStatus.BACKLOG, {"status": TaskStatus.READY})
            if cas_res:
                await self.service.bus.publish(KanbanEvent("task.promoted", task.id))
                report.promoted += 1

        # 3. Roll-up
        rollup_cands = await self.store.rollup_candidates()
        for task in rollup_cands:
            children_tasks = await self.store.list_tasks(board_id=task.board_id) # Optimization: could be filtered to parent_id
            children_payloads = {c.id: c.result_payload for c in children_tasks if c.parent_id == task.id}

            cas_res = await self.store.cas_task(
                task.id,
                TaskStatus.BACKLOG,
                {"status": TaskStatus.COMPLETED, "result_payload": {"children": children_payloads}}
            )
            if cas_res:
                await self.service.bus.publish(KanbanEvent("task.completed", task.id))
                report.rolled_up += 1

        # 4. Assign
        ready_tasks = await self.store.list_tasks(status=TaskStatus.READY)
        if ready_tasks:
            idle_workers = await self.store.list_workers(status=WorkerStatus.IDLE)
            available_workers = [w for w in idle_workers if not self.breaker.is_open(w)]

            for task in ready_tasks:
                if not available_workers:
                    break

                # Worker Wahl
                candidates = []
                for w in available_workers:
                    # Routing-Guard: Worker mit runtime "llm" oder "noop" koennen keine Repo-Tasks ausfuehren
                    if task.workspace_repo:
                        soul_runtime = parse_soul(w.soul_md).frontmatter.get("runtime", "").lower()
                        if soul_runtime in {"llm", "noop"}:
                            continue
                    # Der Reparatur-Worker bleibt frei fuer Reparaturen (faults.py)
                    if REPAIR_SKILL in w.skills and REPAIR_SKILL not in task.required_skills:
                        continue
                    if set(task.required_skills) <= set(w.skills):
                        candidates.append(w)

                if not candidates:
                    continue

                candidates.sort(key=lambda w: (w.fail_count, w.uid))
                worker = candidates[0]

                assigned = await self.assign_specific(task.id, worker.uid)
                if assigned:
                    available_workers.remove(worker)
                    report.assigned += 1
                    report.spawned += 1

        if wait and self._active:
            await asyncio.gather(*self._active.values(), return_exceptions=True)

        return report

    async def assign_specific(self, task_id: str, worker_uid: str) -> bool:
        task = await self.store.get_task(task_id)
        worker = await self.store.get_worker(worker_uid)

        if not task or task.status != TaskStatus.READY:
            return False
        if not worker or worker.status != WorkerStatus.IDLE or self.breaker.is_open(worker):
            return False

        ttl = self._lease_s()

        lock_worker = await self.locks.acquire(f"worker:{worker_uid}", self.owner_id, ttl)
        if not lock_worker:
            return False

        lock_task = await self.locks.acquire(f"task:{task_id}", self.owner_id, ttl)
        if not lock_task:
            await self.locks.release(f"worker:{worker_uid}", self.owner_id)
            return False

        worker_cas = await self.store.cas_worker(worker_uid, WorkerStatus.IDLE, {"status": WorkerStatus.BUSY})
        if not worker_cas:
            await self.locks.release(f"worker:{worker_uid}", self.owner_id)
            await self.locks.release(f"task:{task_id}", self.owner_id)
            return False

        now_iso = datetime.now(UTC).isoformat()
        task_cas = await self.store.cas_task(
            task_id,
            TaskStatus.READY,
            {"status": TaskStatus.IN_PROGRESS, "assigned_worker_uid": worker_uid, "started_at": now_iso}
        )

        if not task_cas:
            await self.store.cas_worker(worker_uid, WorkerStatus.BUSY, {"status": WorkerStatus.IDLE})
            await self.locks.release(f"worker:{worker_uid}", self.owner_id)
            await self.locks.release(f"task:{task_id}", self.owner_id)
            return False

        await self.heartbeats.beat(task_id, ttl, worker_uid=worker_uid)

        task_obj = asyncio.create_task(self._run_worker(task_cas, worker_cas))
        self._active[task_id] = task_obj

        # Clean up _active when done
        task_obj.add_done_callback(lambda _: self._active.pop(task_id, None))
        return True

    def _lease_s(self) -> float:
        """Gueltigkeit von Locks und Token. Ohne Limit eine Stunde; ``_keep_alive`` verlaengert sie."""
        return (self.config.run_limit_s or 3600.0) + 60

    async def _keep_alive(self, task_id: str, worker_uid: str, token: str) -> None:
        """Haelt Locks und Token eines Laufs gueltig, solange der Dispatcher ihn betreut."""
        while True:
            await asyncio.sleep(60.0)
            try:
                for key in (f"task:{task_id}", f"worker:{worker_uid}"):
                    await self.locks.refresh(key, self.owner_id, self._lease_s())
                await self.tokens.put(token, {"task_id": task_id, "worker_uid": worker_uid}, self._lease_s())
            except Exception as e:
                self.log.warning(f"Verlaengern von Locks/Token fuer {task_id} fehlgeschlagen: {e}")

    async def _beat_while_finishing(self, task_id: str, worker_uid: str) -> None:
        """Lebenszeichen fuer die Zeit nach dem Worker (Limb-Auftrag, Gate, Merge).

        Dort schreibt kein Worker mehr Heartbeats; der Reaper hielte den Lauf sonst fuer tot.
        """
        while True:
            with contextlib.suppress(Exception):
                await self.heartbeats.beat(task_id, self.config.heartbeat_ttl_s, worker_uid=worker_uid)
            await asyncio.sleep(self.config.heartbeat_s)

    async def _save_unfinished_work(self, work_dir: Path, run_id: str) -> bool:
        """Committet den Zwischenstand eines abgebrochenen Laufs auf seinen Branch."""
        rc, _out, err = await self._git(work_dir, "add", "-A")
        if rc == 0:
            rc, _out, err = await self._git(
                work_dir, "-c", "user.name=nio-kanban", "-c", "user.email=kanban@nio.invalid",
                "commit", "--no-verify", "--allow-empty", "-m", f"Zwischenstand Kanban Run {run_id} (unvollstaendig)",
            )
        if rc != 0:
            self.log.warning(f"Zwischenstand von {run_id} nicht gesichert: {err.strip()}")
        return rc == 0

    async def _rejected_branch(self, repo: str, run_id: str) -> str:
        """Freier Name fuer behaltene Arbeit; ein wieder freigegebener Task nutzt dieselbe Run-ID."""
        name = f"kanban/rejected/{run_id}"
        rc, _out, _err = await self._git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}")
        return f"{name}-{datetime.now(UTC):%Y%m%dT%H%M%S}" if rc == 0 else name

    async def _run_worker(self, task: KanbanTask, worker: Worker) -> None:
        run_id = f"{task.id}-a{task.attempts}"
        run_dir = self.config.workspace_dir / "runs" / run_id
        work_dir = run_dir / "work"
        # Vor dem ``try`` gebunden: das ``finally`` raeumt auch nach einem fruehen
        # Fehler auf, ohne an einer ungebundenen Variable zu scheitern.
        token: str | None = None
        injected: tuple[str, ...] = ()
        branch = f"kanban/{run_id}"
        worktree_created = False
        base_branch: str | None = None
        kept_as = ""  # Branchname der behaltenen Arbeit
        keep_worktree = False  # nur wenn sich ein Zwischenstand nicht committen liess
        helpers: list[asyncio.Task[None]] = []
        keep_branch = False  # nicht gemergte, aber abgeschlossene Arbeit bleibt zur Analyse erhalten

        try:
            in_dir = run_dir / "in"
            out_dir = run_dir / "out"

            in_dir.mkdir(parents=True, exist_ok=True)
            out_dir.mkdir(parents=True, exist_ok=True)
            work_dir.mkdir(parents=True, exist_ok=True)

            # Write task.json
            import json

            from core.atomic import atomic_write_bytes
            task_json = json.dumps(task.to_dict()).encode("utf-8")
            atomic_write_bytes(in_dir / "task.json", task_json)

            # Write SOUL.md
            soul_bytes = worker.soul_md.encode("utf-8")
            atomic_write_bytes(in_dir / "SOUL.md", soul_bytes)

            # Write history.md if it exists
            history_path = self.config.workspace_dir / "workers" / worker.uid / "history.md"
            if history_path.exists():
                atomic_write_bytes(in_dir / "history.md", history_path.read_bytes())

            # Setup Git worktree
            git_repo = None
            if task.workspace_repo:
                git_repo = task.workspace_repo
                try:
                    # Zielzweig fuer den spaeteren Merge festhalten; detached HEAD -> None -> kein Merge.
                    base_branch = await self._current_branch(git_repo)
                    subprocess.run(
                        ["git", "-C", git_repo, "worktree", "add", str(work_dir), "-b", branch],
                        check=True,
                        capture_output=True
                    )
                    worktree_created = True
                except subprocess.CalledProcessError as e:
                    self.log.error(f"Failed to setup git worktree: {e.stderr.decode()}")
                    await self.breaker.record_failure(task.id, worker.uid, "git worktree setup failed")
                    return

            # Das Task-Token bekommt nur, wer die Kanban-Tools wirklich nutzt.
            secrets_env: dict[str, str] = {}
            if uses_kanban_tools(worker.soul_md):
                token = secrets.token_urlsafe(32)
                await self.tokens.put(token, {"task_id": task.id, "worker_uid": worker.uid}, self._lease_s())
                helpers.append(asyncio.create_task(self._keep_alive(task.id, worker.uid, token)))
                secrets_env["NIO_KANBAN_TASK_TOKEN"] = token
            source = secret_environment()
            soul = parse_soul(worker.soul_md)
            is_llm = soul.frontmatter.get("runtime", "").lower() == "llm"
            if is_llm:
                secrets_env.update(llm_worker_environment(self.config.secret_allowlist, provider_id=soul.frontmatter.get("provider", "")))
            else:
                for n in self.config.secret_allowlist:
                    if n in source:
                        secrets_env[n] = source[n]
            injected = secret_values(secrets_env)

            # Use specific log function logic here to only log names of secrets
            await self.service.ledger.append(
                actor="system",
                action="worker.spawn",
                category="worker",
                payload={"worker_uid": worker.uid, "task_id": task.id, "secrets_injected": list(secrets_env.keys())}
            )

            async def hb_callback():
                await self.heartbeats.beat(task.id, self.config.heartbeat_ttl_s, worker_uid=worker.uid)

            spec = SandboxSpec(
                run_id=run_id,
                task=task,
                worker=worker,
                run_dir=run_dir,
                env={}, # Not requested
                secrets=secrets_env,
                image=self.config.image,
                deadline_s=self.config.run_limit_s
            )

            result = await self.sandbox.run(spec, on_heartbeat=hb_callback)
            helpers.append(asyncio.create_task(self._beat_while_finishing(task.id, worker.uid)))
            outcome = await sync_back(
                store=self.store,
                vault=self.vault,
                workspace_dir=self.config.workspace_dir,
                task=task,
                worker=worker,
                result=result,
                secrets=injected,
            )

            # Check if status has been updated externally
            curr_task = await self.store.get_task(task.id)

            if curr_task and curr_task.status == TaskStatus.IN_PROGRESS:
                decision = GateDecision("merged")
                # Safety-Netz statt Frist: ein Neustart liefe in dieselbe Uhr -> Mensch entscheidet (Protokoll 3.2).
                net_hit = result.timed_out and self.config.task_deadline_s is None
                if result.timed_out and worktree_created:
                    keep_branch = await self._save_unfinished_work(work_dir, run_id)
                    keep_worktree = not keep_branch
                if outcome.status == "completed" and worktree_created and task.workspace_repo:
                    decision = await self._gate_and_merge(
                        repo=task.workspace_repo, work_dir=work_dir, branch=branch, base_branch=base_branch,
                        run_id=run_id, task_id=task.id,
                    )
                    keep_branch = decision.kind != "merged"
                if net_hit:
                    where = ""
                    if worktree_created:
                        if keep_branch:
                            kept_as = await self._rejected_branch(str(task.workspace_repo), run_id)
                        where = f" Zwischenstand: {kept_as or work_dir}."
                    await self.service.block(
                        task.id,
                        f"Safety-Netz nach {self.config.safety_net_s:g}s (kein Aufgabenlimit).{where} "
                        "Task zerlegen oder NIO_KANBAN_SAFETY_NET_S anheben (0 = aus).",
                        actor="system",
                    )
                elif outcome.status == "completed" and decision.kind == "parked":
                    # Umgebung/Policy: ein Retry wuerde nur Versuche verbrennen -> Mensch muss ran.
                    await self.service.block(task.id, f"sandbox gate parked: {decision.reason}", actor="system")
                elif outcome.status == "completed" and decision.kind == "rejected":
                    # Fail-closed: kein Merge, der Task geht ueber den Breaker in den Retry.
                    await self.breaker.record_failure(task.id, worker.uid, decision.reason, exit_code=result.exit_code)
                elif outcome.status == "completed":
                    payload = dict(outcome.result_payload or {})
                    if worktree_created:
                        # Sichtbar machen, dass die Arbeit im Zielzweig gelandet ist (Gate gruen + Merge ok).
                        payload["merge"] = {"merged": True, "branch": branch, "target": base_branch}
                    await self.service.complete(task.id, payload, actor=f"worker:{worker.uid}")
                    await self.breaker.record_success(worker.uid)
                elif outcome.status == "blocked":
                    await self.service.block(task.id, outcome.reason, actor=f"worker:{worker.uid}")
                else: # failed
                    await self.breaker.record_failure(task.id, worker.uid, outcome.reason, exit_code=result.exit_code)

            # sync_back schreibt vor dem Statuswechsel, die Notiz braucht den Endstand.
            final_task = await self.store.get_task(task.id)
            if final_task:
                try:
                    self.vault.write_task(final_task)
                except (OSError, ValueError) as e:
                    self.log.warning(f"Vault-Notiz fuer {task.id} nicht aktualisiert: {e}")

        except Exception as e:
            safe = redact_text(str(e), injected)
            self.log.exception(f"Error in _run_worker for {task.id}: {safe}")
            await self.breaker.record_failure(task.id, worker.uid, f"Internal error: {safe}")
        finally:
            for helper in helpers:
                helper.cancel()
            await asyncio.gather(*helpers, return_exceptions=True)
            if token is not None:
                await self.tokens.revoke(token)
            await self.heartbeats.clear(task.id)
            await self.locks.release(f"task:{task.id}", self.owner_id)
            await self.locks.release(f"worker:{worker.uid}", self.owner_id)

            # Only switch IDLE if it's currently BUSY (it might have been changed externally)
            curr_worker = await self.store.get_worker(worker.uid)
            if curr_worker and curr_worker.status == WorkerStatus.BUSY:
                await self.store.cas_worker(worker.uid, WorkerStatus.BUSY, {"status": WorkerStatus.IDLE})

            # Erst nach Gate/Merge aufraeumen. ``git -C <repo>``: der Dispatcher-cwd ist nicht das Ziel-Repo.
            if worktree_created and task.workspace_repo and not keep_worktree:
                branch_step = (["branch", "-m", branch, kept_as or await self._rejected_branch(task.workspace_repo, run_id)] if keep_branch
                               else ["branch", "-D", branch])
                for argv in (["worktree", "remove", "--force", str(work_dir)], branch_step):
                    try:
                        rc, _out, err = await self._git(task.workspace_repo, *argv)
                        if rc != 0:
                            self.log.warning(f"git {' '.join(argv)} failed: {err.strip()}")
                    except Exception as e:
                        self.log.warning(f"git {' '.join(argv)} failed: {e}")

    # -- Sandbox-Gate und Merge ------------------------------------------------

    async def _current_branch(self, repo: str) -> str | None:
        rc, out, _err = await self._git(repo, "symbolic-ref", "--quiet", "--short", "HEAD")
        return (out.strip() or None) if rc == 0 else None

    async def _git(self, repo: str | Path, *args: str) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            "git", "-C", str(repo), *args,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        return proc.returncode or 0, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")

    async def run_sandbox_gate(self, work_dir: Path, run_id: str, live_repo: str) -> GateDecision:
        """Ruft ``sandbox_gate.py --worktree --run-id --live-repo`` auf. Fail-closed: nur Exit 0 ist gruen.

        Rot durch den Code (Exit 1 mit ``failed_stage`` compile/unittest/smoke) -> ``rejected``.
        Alles andere -- Skript fehlt, Timeout, Ausnahme, Exit 2, Vorbereitungsfehler, Policy -> ``parked``.
        """
        script = self.config.gate_script
        if not script.is_file():
            return GateDecision("parked", f"sandbox gate missing: {script}")
        proc: asyncio.subprocess.Process | None = None
        # Das Gate hat ein eigenes Budget (Standard 110 s); es muss knapp vor dem Dispatcher enden.
        budget_s = max(1.0, self.config.gate_timeout_s - 10.0)
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, str(script), "--worktree", str(work_dir), "--run-id", run_id, "--live-repo", live_repo,
                "--timeout", f"{budget_s:g}",
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            out, err = await asyncio.wait_for(proc.communicate(), timeout=self.config.gate_timeout_s)
        except TimeoutError:
            return GateDecision("parked", f"sandbox gate timeout (>{self.config.gate_timeout_s:g}s)")
        except Exception as e:
            return GateDecision("parked", f"sandbox gate error: {e}")
        finally:
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
        report = self._gate_report(out)
        if proc.returncode == 0:
            if report is not None and report.get("passed") is False:
                return GateDecision("parked", "sandbox gate exit 0 but report says not passed")
            return GateDecision("merged")
        tail = (out + err).decode("utf-8", "replace").strip()[-500:]
        reason = f"sandbox gate failed (exit {proc.returncode}): {tail}"
        if (proc.returncode == 1 and report is not None and not report.get("error")
                and isinstance(report.get("failed_stage"), str) and report["failed_stage"] != "policy"):
            return GateDecision("rejected", reason)
        return GateDecision("parked", reason)

    @staticmethod
    def _gate_report(stdout: bytes) -> dict[str, Any] | None:
        """Letzte JSON-Zeile des Gates (Vertrag: genau eine), sonst None."""
        for line in reversed(stdout.decode("utf-8", "replace").splitlines()):
            with contextlib.suppress(ValueError):
                data = json.loads(line)
                if isinstance(data, dict):
                    return data
        return None

    async def _gate_and_merge(
        self, *, repo: str, work_dir: Path, branch: str, base_branch: str | None, run_id: str, task_id: str
    ) -> GateDecision:
        """Gate pruefen und Branch per ``--no-ff`` mergen."""
        try:
            decision = await self._gate_and_merge_inner(
                repo=repo, work_dir=work_dir, branch=branch, base_branch=base_branch, run_id=run_id
            )
        except Exception as e:
            decision = GateDecision("parked", f"gate/merge error: {e}")
        with contextlib.suppress(Exception):
            await self.service.ledger.append(
                actor="system", action=f"worker.{decision.kind}", category="worker", subject=task_id,
                payload={"run_id": run_id, "branch": branch, "target": base_branch, "reason": decision.reason},
            )
        if decision.kind != "merged":
            self.log.warning(f"Run {run_id} {decision.kind}: {decision.reason}")
        return decision

    async def _gate_and_merge_inner(
        self, *, repo: str, work_dir: Path, branch: str, base_branch: str | None, run_id: str
    ) -> GateDecision:
        # Getestet wird der committete Stand, gemerged der Branch: Uncommittetes waere ungeprueft.
        rc, out, err = await self._git(work_dir, "status", "--porcelain", "--untracked-files=no")
        if rc != 0:
            return GateDecision("parked", f"worktree status failed: {err.strip()}")
        if out.strip():
            return GateDecision("rejected", "worktree has uncommitted changes to tracked files")

        decision = await self.run_sandbox_gate(work_dir, run_id, repo)
        if decision.kind != "merged":
            return decision

        if base_branch is None:
            return GateDecision("parked", "target checkout had no branch (detached HEAD)")

        lock = self._merge_locks.setdefault(str(Path(repo).resolve()), asyncio.Lock())
        async with lock:
            if await self._current_branch(repo) != base_branch:
                return GateDecision("parked", f"target checkout is no longer on {base_branch}")
            rc, out, err = await self._git(repo, "status", "--porcelain", "--untracked-files=no")
            if rc != 0 or out.strip():
                return GateDecision("parked", "target checkout is not clean")
            rc, out, err = await self._git(repo, "merge", "--no-ff", "--no-edit", "-m", f"Auto-merge Kanban Run {run_id}", branch)
            if rc != 0:
                await self._git(repo, "merge", "--abort")
                # Konflikt mit neuerem Zielstand: ein neuer Lauf zweigt vom aktuellen Stand ab.
                return GateDecision("rejected", f"git merge failed: {(err or out).strip()[-500:]}")
        return GateDecision("merged")

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.tick()
            except Exception as e:
                self.log.error(f"Dispatcher tick error: {e}", exc_info=True)
                # Fail-safe audit
                with contextlib.suppress(Exception):
                    await self.service.ledger.append(
                        actor="system", action="system.dispatcher_error", category="system", payload={"error": str(e)}
                    )

            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self.config.tick_s)

    async def cancel(self, task_id: str) -> None:
        task = await self.store.get_task(task_id)
        if task:
            run_id = f"{task_id}-a{task.attempts}"
            await self.sandbox.cancel(run_id)
