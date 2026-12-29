"""Konfiguration des Hermes-Kanban -- ausschliesslich aus ``NIO_KANBAN_*``-Variablen.

Bewusst **nicht** in ``neu.config.json``/``core/config.py``: beide stehen unter
``human_only_globs`` (Constitution Guard). Das Kanban ist additiv und bringt seine
Stellschrauben selbst mit; jede hat einen Default, der ohne Docker, Redis und
Postgres lauffaehig ist.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

__all__ = ["KanbanConfig"]

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _float(env: Mapping[str, str], key: str, default: float) -> float:
    raw = env.get(key, "").strip()
    return float(raw) if raw else default


def _int(env: Mapping[str, str], key: str, default: int) -> int:
    raw = env.get(key, "").strip()
    return int(raw) if raw else default


def _path(env: Mapping[str, str], key: str, root: Path, default: str) -> Path:
    raw = env.get(key, "").strip()
    path = Path(raw) if raw else Path(default)
    return path if path.is_absolute() else root / path


def _csv(env: Mapping[str, str], key: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in env.get(key, "").split(",") if part.strip())


@dataclass(frozen=True)
class KanbanConfig:
    repo_root: Path = _REPO_ROOT
    stop_file: Path = _REPO_ROOT / "runtime" / "STOP"
    # Backends
    store: str = "sqlite"  # sqlite | postgres
    sqlite_path: Path = _REPO_ROOT / "runtime" / "kanban" / "kanban.db"
    pg_dsn: str = ""
    bus: str = "memory"  # memory | redis
    redis_url: str = "redis://127.0.0.1:6379/0"
    sandbox: str = "docker"  # subprocess | docker
    # "http": Worker mit runtime: llm laufen ueber LLMRequestSandbox (nur HTTP, llm-only),
    # weil Docker-Worker ohne Netz laufen. Leer: alle Worker ueber ``sandbox``.
    llm_transport: str = ""
    # Docker-JIT-Sandbox
    image: str = "python:3.12-slim"
    cpus: str = "1.0"
    memory: str = "512m"
    pids_limit: int = 256
    network: str = "none"
    # OpenCode-Worker: eigenes Image und internes Netz (``docker network create --internal``),
    # dessen einziger Ausgang der model-relay auf freellmapi:3001 und ollama:11434 ist.
    opencode_image: str = "nio-opencode-worker:latest"
    opencode_network: str = "nio-opencode-model"
    docker_bin: str = "docker"
    # Nur abschalten, wenn das Image keine Setuid-Dateien hat: Snap-Docker bricht damit schon ``exec`` ab.
    docker_no_new_privileges: bool = True
    # Takt und Fristen
    tick_s: float = 2.0
    heartbeat_s: float = 5.0
    heartbeat_ttl_s: float = 20.0
    reaper_grace_s: float = 30.0
    # Wie Protokoll 1.2: ohne Vorgabe wird die Zeit eines Tasks gemessen, nicht begrenzt.
    # ``safety_net_s`` ist reiner Zombie-Schutz (None = auch der ist aus).
    task_deadline_s: float | None = None
    safety_net_s: float | None = 3600.0
    stop_grace_s: float = 10.0
    max_concurrent: int = 1
    # Circuit-Breaker
    breaker_threshold: int = 3
    breaker_cooldown_s: float = 600.0
    # Selbstreparatur (faults.py): aus = Fehler nur erkennen und anzeigen
    self_repair: bool = True
    meta_breaker_threshold: int = 2
    # Sandbox-Gate (fail-closed): ohne gruenes Gate kein Merge des Worker-Branches
    gate_script: Path = _REPO_ROOT / "tools" / "selfcode" / "sandbox_gate.py"
    gate_timeout_s: float = 900.0
    # Dateisystem
    workspace_dir: Path = _REPO_ROOT / "workspace" / "kanban"
    vault_dir: Path = _REPO_ROOT / "workspace" / "obsidian"
    # Geheimnisse / API
    secret_allowlist: tuple[str, ...] = field(default_factory=tuple)
    api_token: str = ""
    # Eigenes Token fuer Apollo: nur die Routen, die die UI braucht.
    apollo_token: str = ""
    api_host: str = "127.0.0.1"
    api_port: int = 8740
    sandbox_api_url: str = "http://host.docker.internal:8740"
    # Telegram
    telegram_token: str = ""
    telegram_chat_id: str = ""

    @property
    def run_limit_s(self) -> float | None:
        """Wann ein Lauf hart endet: ausdrueckliche Frist, sonst Safety-Netz, sonst nie."""
        return self.task_deadline_s if self.task_deadline_s is not None else self.safety_net_s

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, *, repo_root: Path | None = None) -> KanbanConfig:
        from orchestrator.secret_manager import secret_environment

        e = secret_environment(env)
        root = Path(e.get("NEU_ROOT") or repo_root or _REPO_ROOT).resolve()
        return cls(
            repo_root=root,
            stop_file=root / "runtime" / "STOP",
            store=e.get("NIO_KANBAN_STORE", "sqlite").strip() or "sqlite",
            sqlite_path=_path(e, "NIO_KANBAN_SQLITE_PATH", root, "runtime/kanban/kanban.db"),
            pg_dsn=e.get("NIO_KANBAN_PG_DSN", ""),
            bus=e.get("NIO_KANBAN_BUS", "memory").strip() or "memory",
            redis_url=e.get("NIO_KANBAN_REDIS_URL", "redis://127.0.0.1:6379/0"),
            sandbox=e.get("NIO_KANBAN_SANDBOX", "docker").strip() or "docker",
            llm_transport=e.get("NIO_KANBAN_LLM_TRANSPORT", "").strip().lower(),
            image=e.get("NIO_KANBAN_IMAGE", "python:3.12-slim"),
            cpus=e.get("NIO_KANBAN_CPUS", "1.0"),
            memory=e.get("NIO_KANBAN_MEMORY", "512m"),
            pids_limit=_int(e, "NIO_KANBAN_PIDS", 256),
            network=e.get("NIO_KANBAN_NETWORK", "none"),
            opencode_image=e.get("NIO_KANBAN_OPENCODE_IMAGE", "nio-opencode-worker:latest").strip() or "nio-opencode-worker:latest",
            opencode_network=e.get("NIO_KANBAN_OPENCODE_NETWORK", "nio-opencode-model").strip() or "nio-opencode-model",
            docker_bin=e.get("NIO_KANBAN_DOCKER_BIN", "docker"),
            docker_no_new_privileges=e.get("NIO_KANBAN_DOCKER_NO_NEW_PRIVILEGES", "1").strip() != "0",
            tick_s=_float(e, "NIO_KANBAN_TICK_S", 2.0),
            heartbeat_s=_float(e, "NIO_KANBAN_HEARTBEAT_S", 5.0),
            heartbeat_ttl_s=_float(e, "NIO_KANBAN_HEARTBEAT_TTL_S", 20.0),
            reaper_grace_s=_float(e, "NIO_KANBAN_REAPER_GRACE_S", 30.0),
            task_deadline_s=_float(e, "NIO_KANBAN_TASK_DEADLINE_S", 0.0) or None,
            safety_net_s=_float(e, "NIO_KANBAN_SAFETY_NET_S", 3600.0) or None,
            stop_grace_s=_float(e, "NIO_KANBAN_STOP_GRACE_S", 10.0),
            max_concurrent=max(1, _int(e, "NIO_KANBAN_MAX_CONCURRENT", 1)),
            breaker_threshold=max(1, _int(e, "NIO_KANBAN_BREAKER_THRESHOLD", 3)),
            breaker_cooldown_s=_float(e, "NIO_KANBAN_BREAKER_COOLDOWN_S", 600.0),
            self_repair=e.get("NIO_KANBAN_SELF_REPAIR", "1").strip() != "0",
            meta_breaker_threshold=max(1, _int(e, "NIO_KANBAN_META_BREAKER", 2)),
            gate_script=_path(e, "NIO_KANBAN_GATE_SCRIPT", root, "tools/selfcode/sandbox_gate.py"),
            gate_timeout_s=_float(e, "NIO_KANBAN_GATE_TIMEOUT_S", 900.0),
            workspace_dir=_path(e, "NIO_KANBAN_WORKSPACE", root, "workspace/kanban"),
            vault_dir=_path(e, "NIO_OBSIDIAN_VAULT", root, "workspace/obsidian"),
            secret_allowlist=_csv(e, "NIO_KANBAN_SECRET_ALLOWLIST"),
            api_token=e.get("NIO_KANBAN_API_TOKEN", ""),
            apollo_token=e.get("NIO_KANBAN_APOLLO_TOKEN", ""),
            api_host=e.get("NIO_KANBAN_API_HOST", "127.0.0.1"),
            api_port=_int(e, "NIO_KANBAN_API_PORT", 8740),
            sandbox_api_url=e.get("NIO_KANBAN_SANDBOX_API_URL", "http://host.docker.internal:8740"),
            telegram_token=e.get("TELEGRAM_BOT_TOKEN", ""),
            telegram_chat_id=e.get("TELEGRAM_CHAT_ID", ""),
        )
