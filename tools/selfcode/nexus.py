"""Nexus -- unabhaengige Telemetrie- und Audit-Instanz (ExecutionLedger).

Nexus schreibt jede Phase eines Self-Code-Auftrags an zwei Stellen unter
``runtime/`` (fuer Limbs ueber ``denied_globs`` gesperrt -- ein ausfuehrender
Limb hat keinen Schreibzugriff auf seine eigene Pruefung):

* ``runtime/ledger/execution.jsonl`` -- das **ExecutionLedger**: ein
  JSON-Objekt pro Zeile, fortlaufend nummeriert, nur anhaengend (append-only,
  ``fsync`` nach jedem Eintrag). Wird nie umgeschrieben.
* ``runtime/system.log`` -- Klartextspiegel derselben Ereignisse, eine Zeile
  pro Eintrag, fuer Menschen lesbar.

Nexus vertraut keinem Aufrufer bei Pruefsummen: :func:`sha256_file` berechnet
sie hier. Die Datenstruktur des Eintrags ist :class:`LedgerEntry`; das
Result-Evelope der Direktive (Abschnitt 4) liest sich direkt daraus ab.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

#: Relativpfad des Ledgers unterhalb der Laufzeitwurzel (``runtime/``).
LEDGER_RELPATH = Path("ledger") / "execution.jsonl"

#: Name der Klartext-Logdatei unterhalb der Laufzeitwurzel.
SYSTEM_LOG_NAME = "system.log"

#: Maximal gelesene Blockgroesse beim Hashen (64 KiB).
_HASH_BLOCK = 64 * 1024


def sha256_bytes(data: bytes) -> str:
    """SHA-256 ueber ``data`` als Hexstring."""
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path | str) -> str:
    """SHA-256 ueber den Inhalt einer Datei; ``""`` wenn die Datei nicht existiert."""
    digest = hashlib.sha256()
    try:
        with Path(path).open("rb") as handle:
            for block in iter(lambda: handle.read(_HASH_BLOCK), b""):
                digest.update(block)
    except FileNotFoundError:
        return ""
    return digest.hexdigest()


def utc_now_iso() -> str:
    """UTC-Zeitstempel im Protokollformat (Sekunden, ``Z``)."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def sha256_mapping(paths: list[str], root: Path) -> dict[str, str]:
    """``{relativer Pfad: sha256}`` fuer jede Datei unter ``root``; fehlende Dateien als ``""``."""
    return {rel: sha256_file(root / rel) for rel in paths}


@dataclass(frozen=True)
class LedgerEntry:
    """Ein Eintrag im ExecutionLedger. Felder des Result-Evelopes sind direkt enthalten."""

    seq: int
    ts: str
    event: str
    job_id: str
    noir_risk_tier: str = "-"
    verifier_kernel: str = "-"
    verification_exit_code: int | None = None
    paths: list[str] = field(default_factory=list)
    backup_sha256: dict[str, str] = field(default_factory=dict)
    post_patch_sha256: dict[str, str] = field(default_factory=dict)
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class Ledger:
    """Append-only ExecutionLedger mit Klartextspiegel.

    ``root`` ist die Laufzeitwurzel (Default ``runtime/``). ``system_log`` kann
    abweichend gesetzt werden (Tests), Default ist ``root / system.log``.
    """

    def __init__(self, root: Path | str, *, system_log: Path | str | None = None) -> None:
        self.root = Path(root)
        self.ledger_path = self.root / LEDGER_RELPATH
        self.system_log_path = Path(system_log) if system_log is not None else self.root / SYSTEM_LOG_NAME
        self._seq = 0
        self._loaded = False

    # ------------------------------------------------------------------ Lesen
    @property
    def seq(self) -> int:
        """Nummer des naechsten Eintrags (1-basiert). Wird beim ersten Zugriff gezaehlt."""
        if not self._loaded:
            self._loaded = True
            try:
                with self.ledger_path.open("r", encoding="utf-8") as handle:
                    self._seq = sum(1 for line in handle if line.strip())
            except FileNotFoundError:
                self._seq = 0
        return self._seq

    def entries(self, job_id: str | None = None) -> list[dict[str, Any]]:
        """Alle Eintraege (optional gefiltert nach ``job_id``) in Schreibreihenfolge."""
        try:
            lines = self.ledger_path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        result = []
        for line in lines:
            if not line.strip():
                continue
            entry = json.loads(line)
            if job_id is None or entry.get("job_id") == job_id:
                result.append(entry)
        return result

    def events(self, job_id: str) -> list[str]:
        """Nur die Ereignisnamen eines Auftrags -- die Phasenfolge im Ledger."""
        return [str(entry.get("event")) for entry in self.entries(job_id)]

    # --------------------------------------------------------------- Schreiben
    def append(
        self,
        event: str,
        *,
        job_id: str,
        noir_risk_tier: str = "-",
        verifier_kernel: str = "-",
        verification_exit_code: int | None = None,
        paths: list[str] | tuple[str, ...] = (),
        backup_sha256: dict[str, str] | None = None,
        post_patch_sha256: dict[str, str] | None = None,
        detail: dict[str, Any] | None = None,
    ) -> LedgerEntry:
        """Haengt einen Eintrag an und spiegelt ihn nach ``system.log``. Gibt den Eintrag zurueck."""
        self._seq = self.seq + 1
        entry = LedgerEntry(
            seq=self._seq,
            ts=utc_now_iso(),
            event=event,
            job_id=job_id,
            noir_risk_tier=noir_risk_tier,
            verifier_kernel=verifier_kernel,
            verification_exit_code=verification_exit_code,
            paths=list(paths),
            backup_sha256=dict(backup_sha256 or {}),
            post_patch_sha256=dict(post_patch_sha256 or {}),
            detail=dict(detail or {}),
        )
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with self.ledger_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry.to_dict(), ensure_ascii=False, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        self.log(
            f"{entry.event} job={entry.job_id} tier={entry.noir_risk_tier} kernel={entry.verifier_kernel} "
            f"exit={entry.verification_exit_code if entry.verification_exit_code is not None else '-'} seq={entry.seq}"
        )
        return entry

    def log(self, message: str) -> None:
        """Schreibt eine Klartextzeile ``<ts> [nexus] <message>`` nach ``system.log``."""
        self.system_log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.system_log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"{utc_now_iso()} [nexus] {message}\n")
            handle.flush()
            os.fsync(handle.fileno())
