"""Capability Resolver — Analyse -> Recherche -> Auswahl oder Limb-Bedarf.

Implementiert die ersten drei Primordials auf dem echten NIO-Bestand:

* **ROUGE**: Zerlegt das Problem deterministisch (``analyse_problem_deterministic``).
* **BLANCHE**: Recherchiert **alle** verfuegbaren Loesungswege:
  1. Aktive (und zur Transparenz auch geplante, gesperrte!) Limbs aus ``limbs/registry.json``
  2. Normative Operationen aus ``protocol/operations.json``
  3. Verifizierte Limb-Accessories aus ``workspace/limbs/accessories.json``
  4. Katalogeintraege aus ``limbs/toolbox_limb.py`` (externe Tools / Leafs)
  5. Optional zusaetzliche Tools aus einer ``ColdStorageRegistry`` (z. B. MCP-Nodes)
* **NOIR**: Prueft Blast-Radius (``green``/``yellow``/``red``), verweigert
  Sprach-Freigaben sowie ``planned``-Limbs und entscheidet strikt fail-closed:
  ``use_existing_limb`` | ``create_new_limb`` | ``blocked``.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from apollo.ciel.manas import (
    BlastRadius,
    CapabilityOption,
    KernelId,
    PrimordialStep,
    ProblemAnalysis,
    ResolutionDecision,
    analyse_problem_deterministic,
    classify_blast_radius,
)
from core.config import NeuConfig
from limbs.toolbox_limb import _load_catalog
from orchestrator.limb_factory import LimbFactory
from orchestrator.runner import LimbRegistry

__all__ = ["MATCH_THRESHOLD", "CapabilityResolver", "ResolutionPlan"]

#: Mindest-Score, damit ein existierender Limb als faehig fuer die Aufgabe gilt.
MATCH_THRESHOLD = 0.45

#: Kanonische Stichwort-Unterstuetzung fuer die realen NIO-Operationen.
_OP_SYNONYMS: dict[str, tuple[str, ...]] = {
    "vault.search": ("vault", "obsidian", "notiz", "notizen", "note", "notes", "suche", "such", "find", "search", "recall", "memory", "speicher"),
    "vault.read": ("vault", "read", "lesen", "lese", "oeffne", "öffne", "notiz"),
    "vault.capture": ("vault", "capture", "save", "speicher", "notier", "merke", "schreib", "note", "notiz"),
    "vault.ping": ("vault", "ping", "status", "health"),
    "sys.ping": ("ping", "status", "health", "lebenszeichen", "alive", "online", "bereit", "ready", "system", "check"),
    "sys.echo": ("echo", "repeat", "wiederhole", "sage", "sag", "test"),
    "toolbox.search": ("toolbox", "tool", "tools", "werkzeug", "werkzeuge", "katalog", "catalog", "capability", "capabilities", "search", "suche"),
    "toolbox.describe": ("toolbox", "describe", "beschreib", "details", "schema"),
    "toolbox.ping": ("toolbox", "ping", "status", "limbs", "tools"),
    "fs.list": ("list", "liste", "ordner", "dir", "directory", "verzeichnis", "files", "dateien"),
    "fs.read_file": ("read", "lesen", "lese", "datei", "file", "cat", "show"),
    "fs.write_file": ("write", "schreib", "datei", "file", "save"),
    "fs.patch": ("patch", "edit", "aendern", "ändern", "replace"),
    "fs.mkdir": ("mkdir", "ordner", "directory", "folder", "erstell"),
    "trading.status": ("trading", "sigma", "status", "health", "market", "markt"),
    "trading.ping": ("trading", "sigma", "ping"),
    "trading.lake_summary": ("lake", "parquet", "summary", "inventar", "daten", "trading"),
    "trading.backtest_run": ("backtest", "strategy", "strategie", "trading"),
    "speech.ping": ("speech", "sprache", "whisper", "stt", "mikro", "audio", "ping", "status"),
    "speech.transcribe": ("transcribe", "transkript", "audio", "aufnahme", "diktat", "speech"),
    "rea.ping": ("rea", "ping", "status"),
    "rea.capabilities": ("rea", "capabilities", "faehigkeiten", "analyse"),
    "rea.doctor": ("rea", "doctor", "diagnose", "check"),
    "rea.analyze": ("rea", "analyze", "analyse", "binary", "bundle", "reverse", "inspect"),
}

#: Verben, die gezielt eine Teil-Operation innerhalb eines Limbs bevorzugen.
_OP_INTENT_BOOST: dict[str, tuple[str, ...]] = {
    "vault.search": ("such", "suche", "search", "find", "recall", "nach"),
    "vault.capture": ("save", "speicher", "notier", "capture", "merke", "schreib", "neu"),
    "vault.read": ("read", "lese", "lesen", "oeffne", "öffne"),
    "sys.ping": ("ping", "status", "health", "online", "ready", "bereit", "lebenszeichen", "hear", "hör"),
    "sys.echo": ("echo", "wiederhole", "repeat"),
    "toolbox.search": ("search", "such", "find", "welche", "list", "zeig"),
    "fs.list": ("list", "liste", "ordner", "dir", "verzeichnis"),
    "trading.lake_summary": ("lake", "parquet", "summary", "inventar"),
    "trading.backtest_run": ("backtest",),
}


@dataclass
class ResolutionPlan:
    analysis: ProblemAnalysis
    options: list[CapabilityOption]
    decision: ResolutionDecision
    chosen: CapabilityOption | None
    blast_radius: BlastRadius
    blocked_reason: str
    trace: list[PrimordialStep]


class CapabilityResolver:
    """Analysiert Aufgaben, recherchiert reale Limbs und entscheidet fail-closed."""

    def __init__(
        self,
        config: NeuConfig | None = None,
        *,
        limb_registry: LimbRegistry | None = None,
        limb_factory: LimbFactory | None = None,
        cold_storage: Any | None = None,
    ) -> None:
        self.config = config or NeuConfig.load()
        self.repo_root = self.config.repo_root
        self.limb_registry = limb_registry or LimbRegistry(self.config)
        self.limb_factory = limb_factory or LimbFactory(self.repo_root, workspace_dir=Path(self.config.workspace_dir))
        self.cold_storage = cold_storage
        self._operations = self._load_operations()

    def _load_operations(self) -> dict[str, dict[str, Any]]:
        path = self.repo_root / "protocol" / "operations.json"
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return dict(data.get("operations") or {}) if isinstance(data, dict) else {}

    def operations_map(self) -> dict[str, dict[str, Any]]:
        return dict(self._operations)

    # ------------------------------------------------------------ ROUGE
    def analyse(self, objective: str, *, kernel: KernelId | None = None, source: str = "typed") -> tuple[ProblemAnalysis, PrimordialStep]:
        t0 = time.monotonic()
        analysis = analyse_problem_deterministic(objective, kernel=kernel, source=source)
        step = PrimordialStep(
            role="ROUGE",
            status="ok",
            summary=(
                f"Domaene={analysis.domain}, Keywords={analysis.intent_keywords[:6]}, "
                f"Kernel={analysis.suggested_kernel}, neuer_Limb_angefordert={analysis.wants_new_limb}"
            ),
            evidence=[f"capabilities={analysis.required_capabilities}", f"non_goals={len(analysis.non_goals)}"],
            duration_ms=int((time.monotonic() - t0) * 1000),
        )
        return analysis, step

    # ------------------------------------------------------------ BLANCHE
    def research(self, analysis: ProblemAnalysis) -> tuple[list[CapabilityOption], PrimordialStep]:
        t0 = time.monotonic()
        lower = analysis.objective.lower()
        kw = set(analysis.intent_keywords)
        options: list[CapabilityOption] = []

        # 1. NEU Limb Registry (limbs/registry.json + protocol/operations.json)
        for name in self.limb_registry.names():
            spec = self.limb_registry.get(name)
            if spec is None:
                continue
            for op in spec.operations:
                op_meta = self._operations.get(op, {})
                risk = str(op_meta.get("risk") or "none")
                elev = str(op_meta.get("requires_elevation") or "none")
                desc = str(op_meta.get("description") or spec.description)
                score, reason = self._score_operation(op, name, desc, lower, kw, analysis.domain, active=spec.usable)
                if score > 0:
                    options.append(
                        CapabilityOption(
                            source="limb_registry",
                            identifier=f"{name}.{op}",
                            limb=name,
                            operation=op,
                            score=round(score, 3),
                            active=spec.usable,
                            executable=spec.usable,
                            risk=risk,
                            requires_elevation=elev,
                            blast_radius=classify_blast_radius(risk, elev),
                            description=desc[:240],
                            reason=reason,
                        )
                    )

        # 2. Verifizierte Accessories (workspace/limbs/accessories.json)
        for slug, acc in self.limb_factory.load_accessories().items():
            if not acc.get("verified"):
                continue
            op = str(acc.get("operation") or f"{slug}.run")
            desc = str(acc.get("description") or "")
            acc_kw = {str(k).lower() for k in (acc.get("keywords") or [])}
            overlap = len(kw & acc_kw)
            exact_hit = slug in lower or op.lower() in lower
            if overlap or exact_hit:
                raw_score = (0.75 if exact_hit else 0.0) + min(0.7, overlap * 0.25)
                options.append(
                    CapabilityOption(
                        source="accessory",
                        identifier=f"{slug}.{op}",
                        limb=slug,
                        operation=op,
                        score=round(min(0.99, raw_score), 3),
                        active=True,
                        executable=True,
                        risk="read",
                        requires_elevation="none",
                        blast_radius="green",
                        description=desc[:240],
                        reason=f"accessory keyword_overlap={overlap}, exact={exact_hit}",
                    )
                )

        # 3. Toolbox-Katalog (externe Tool-Leafs aus docs/knowledge/*/tools/*.md)
        try:
            catalog = _load_catalog(self.repo_root)
            for tool_name, entry in catalog.items():
                if entry.get("source") == "neu":
                    continue  # bereits ueber Limb-Registry erfasst
                hay = f"{tool_name} {entry.get('group', '')} {entry.get('summary', '')}".lower()
                hits = sum(1 for token in kw if token in hay)
                if hits >= 2:
                    access = str(entry.get("access") or "read-only")
                    risk = "read" if access == "read-only" else "write"
                    options.append(
                        CapabilityOption(
                            source="toolbox_catalog",
                            identifier=f"{entry['source']}.{tool_name}",
                            limb=str(entry["source"]),
                            operation=tool_name,
                            score=round(min(0.72, hits * 0.18), 3),
                            active=False,
                            executable=False,
                            risk=risk,
                            requires_elevation="none",
                            blast_radius=classify_blast_radius(risk, "none"),
                            description=str(entry.get("summary") or "")[:240],
                            reason=f"catalog_leaf_hits={hits} (nur Katalog, kein direkter Limb-Handler)",
                        )
                    )
        except Exception:
            pass

        # 4. Optionale Ciel Cold-Storage Tools (z. B. MCP-Nodes)
        if self.cold_storage is not None and kw:
            try:
                hits = self.cold_storage.search(analysis.objective, top_k=3)
                existing_ids = {opt.identifier for opt in options}
                for hit in hits:
                    if hit.name in existing_ids or hit.score < 0.35:
                        continue
                    meta = dict(getattr(hit.record, "meta", {}) or {})
                    risk = str(meta.get("risk") or "read")
                    elev = str(meta.get("requires_elevation") or "none")
                    can_exec = self.cold_storage.get_handler(hit.name) is not None
                    options.append(
                        CapabilityOption(
                            source="ciel_cold_storage",
                            identifier=hit.name,
                            limb=str(meta.get("limb") or "ciel"),
                            operation=str(meta.get("operation") or hit.name),
                            score=round(float(hit.score), 3),
                            active=can_exec,
                            executable=can_exec,
                            risk=risk,
                            requires_elevation=elev,
                            blast_radius=classify_blast_radius(risk, elev),
                            description=str(getattr(hit.record, "description", ""))[:240],
                            reason=f"cold_storage_cosine={hit.score:.2f}",
                        )
                    )
            except Exception:
                pass

        # Ranking: hoeherer Score, dann aktive/ausfuehrbare Limbs bevorzugt.
        options.sort(key=lambda o: (o.score, o.executable, o.active), reverse=True)
        top = options[:8]
        best_desc = f"{top[0].identifier} ({top[0].score:.2f})" if top else "kein Treffer"
        step = PrimordialStep(
            role="BLANCHE",
            status="ok",
            summary=f"{len(options)} Optionen recherchiert; bester Treffer: {best_desc}",
            evidence=[f"{o.source}:{o.identifier}={o.score:.2f}(active={o.active})" for o in top[:5]],
            duration_ms=int((time.monotonic() - t0) * 1000),
        )
        return top, step

    # ------------------------------------------------------------ NOIR
    def gate(
        self,
        analysis: ProblemAnalysis,
        options: list[CapabilityOption],
        *,
        auto_create_limb: bool = True,
        allow_write: bool = True,
    ) -> tuple[ResolutionDecision, CapabilityOption | None, BlastRadius, str, PrimordialStep]:
        t0 = time.monotonic()

        # 1. Gesprochene Freigaben sind absolut verboten (typed-only Vertrag).
        if analysis.source == "voice" and analysis.is_approval_command:
            reason = "Sprach-Freigabe blockiert: Approvals und Denials sind strikt typed-only."
            return (
                "blocked",
                None,
                "red",
                reason,
                PrimordialStep(
                    role="NOIR",
                    status="blocked",
                    summary=reason,
                    evidence=["rule=voice_approval_forbidden", "source=voice"],
                    duration_ms=int((time.monotonic() - t0) * 1000),
                ),
            )

        # 2. Explizite Anforderung eines neuen Limbs -> pruefen, ob nicht bereits ein Accessory existiert.
        if analysis.wants_new_limb:
            existing_acc = next((o for o in options if o.source == "accessory" and o.executable and o.score >= 0.70), None)
            if existing_acc is not None:
                return (
                    "use_existing_limb",
                    existing_acc,
                    existing_acc.blast_radius,
                    "",
                    PrimordialStep(
                        role="NOIR",
                        status="ok",
                        summary=f"Bereits verifiziertes Accessory vorhanden: {existing_acc.identifier}",
                        evidence=[f"blast_radius={existing_acc.blast_radius}"],
                        duration_ms=int((time.monotonic() - t0) * 1000),
                    ),
                )
            if not auto_create_limb:
                reason = "Kein passender Limb vorhanden und auto_create_limb=False."
                return (
                    "blocked",
                    None,
                    "yellow",
                    reason,
                    PrimordialStep(
                        role="NOIR",
                        status="blocked",
                        summary=reason,
                        evidence=["auto_create_limb=false"],
                        duration_ms=int((time.monotonic() - t0) * 1000),
                    ),
                )
            if not allow_write:
                reason = "Read-only-Modus: neues Accessory darf nicht nach workspace/limbs/ geschrieben werden."
                return (
                    "blocked",
                    None,
                    "yellow",
                    reason,
                    PrimordialStep(
                        role="NOIR",
                        status="blocked",
                        summary=reason,
                        evidence=["allow_write=false", "decision=create_new_limb"],
                        duration_ms=int((time.monotonic() - t0) * 1000),
                    ),
                )
            return (
                "create_new_limb",
                None,
                "yellow",
                "",
                PrimordialStep(
                    role="NOIR",
                    status="ok",
                    summary="Neuer Limb wird isoliert in workspace/limbs/ erzeugt (Constitution Guard gewahrt).",
                    evidence=["target=workspace/limbs/", "promotion=human_ticket_required"],
                    duration_ms=int((time.monotonic() - t0) * 1000),
                ),
            )

        # 3. Passenden aktiven, ausfuehrbaren Limb suchen.
        executable_matches = [o for o in options if o.executable and o.active and o.score >= MATCH_THRESHOLD]
        inactive_top = next((o for o in options if not o.active and o.score >= MATCH_THRESHOLD), None)

        if executable_matches:
            chosen = executable_matches[0]
            if chosen.blast_radius == "red":
                reason = (
                    f"Operation '{chosen.operation}' (Limb '{chosen.limb}') hat Blast-Radius RED "
                    f"(risk={chosen.risk}, elevation={chosen.requires_elevation}). "
                    "Benoetigt ein explizites, getipptes Einmal-Ticket (neu approve)."
                )
                return (
                    "blocked",
                    chosen,
                    "red",
                    reason,
                    PrimordialStep(
                        role="NOIR",
                        status="blocked",
                        summary=reason,
                        evidence=[f"op={chosen.operation}", f"risk={chosen.risk}", f"elevation={chosen.requires_elevation}"],
                        duration_ms=int((time.monotonic() - t0) * 1000),
                    ),
                )
            if chosen.blast_radius == "yellow" and not allow_write:
                reason = f"Schreiboperation '{chosen.operation}' ist im aktuellen Modus gesperrt."
                return (
                    "blocked",
                    chosen,
                    "yellow",
                    reason,
                    PrimordialStep(
                        role="NOIR",
                        status="blocked",
                        summary=reason,
                        evidence=[f"op={chosen.operation}", "allow_write=false"],
                        duration_ms=int((time.monotonic() - t0) * 1000),
                    ),
                )
            return (
                "use_existing_limb",
                chosen,
                chosen.blast_radius,
                "",
                PrimordialStep(
                    role="NOIR",
                    status="ok",
                    summary=f"Freigegeben: {chosen.identifier} (Blast-Radius: {chosen.blast_radius.upper()})",
                    evidence=[f"source={chosen.source}", f"risk={chosen.risk}", f"active={chosen.active}"],
                    duration_ms=int((time.monotonic() - t0) * 1000),
                ),
            )

        # 4. Ein geplanter/gesperrter Limb (z. B. openmanus) darf niemals stillschweigend aktiviert werden!
        if inactive_top is not None and inactive_top.source == "limb_registry":
            reason = (
                f"Passender Limb '{inactive_top.limb}' ist nicht aktiv (status!=active, z. B. planned/gesperrt) "
                "und darf nicht automatisch gestartet werden."
            )
            return (
                "blocked",
                inactive_top,
                "red",
                reason,
                PrimordialStep(
                    role="NOIR",
                    status="blocked",
                    summary=reason,
                    evidence=[f"limb={inactive_top.limb}", "rule=active_only"],
                    duration_ms=int((time.monotonic() - t0) * 1000),
                ),
            )

        # 5. Kein bestehender aktiver Limb passt -> neues Accessory erzeugen!
        if not auto_create_limb:
            reason = "Kein aktiver Limb deckt diese Aufgabe ab (auto_create_limb=False)."
            return (
                "blocked",
                None,
                "yellow",
                reason,
                PrimordialStep(
                    role="NOIR",
                    status="blocked",
                    summary=reason,
                    evidence=["matches=0", "auto_create_limb=false"],
                    duration_ms=int((time.monotonic() - t0) * 1000),
                ),
            )
        if not allow_write:
            reason = "Read-only-Modus: neues Accessory darf nicht nach workspace/limbs/ geschrieben werden."
            return (
                "blocked",
                None,
                "yellow",
                reason,
                PrimordialStep(
                    role="NOIR",
                    status="blocked",
                    summary=reason,
                    evidence=["matches=0", "allow_write=false"],
                    duration_ms=int((time.monotonic() - t0) * 1000),
                ),
            )
        return (
            "create_new_limb",
            None,
            "yellow",
            "",
            PrimordialStep(
                role="NOIR",
                status="ok",
                summary="Kein aktiver Limb deckt die Aufgabe ab -> Synthese eines verifizierten Accessories unter workspace/limbs/.",
                evidence=["existing_matches=0", "target=workspace/limbs/", "promotion=human_ticket_required"],
                duration_ms=int((time.monotonic() - t0) * 1000),
            ),
        )

    def resolve(
        self,
        objective: str,
        *,
        kernel: KernelId | None = None,
        source: str = "typed",
        auto_create_limb: bool = True,
        allow_write: bool = True,
    ) -> ResolutionPlan:
        analysis, s_rouge = self.analyse(objective, kernel=kernel, source=source)
        options, s_blanche = self.research(analysis)
        decision, chosen, radius, blocked_reason, s_noir = self.gate(
            analysis, options, auto_create_limb=auto_create_limb, allow_write=allow_write
        )
        return ResolutionPlan(
            analysis=analysis,
            options=options,
            decision=decision,
            chosen=chosen,
            blast_radius=radius,
            blocked_reason=blocked_reason,
            trace=[s_rouge, s_blanche, s_noir],
        )

    # ------------------------------------------------------------ Scoring
    @staticmethod
    def _score_operation(
        operation: str,
        limb_name: str,
        description: str,
        lower_objective: str,
        keywords: set[str],
        domain: str,
        *,
        active: bool,
    ) -> tuple[float, str]:
        op_lower = operation.lower()
        reasons: list[str] = []
        score = 0.0

        # Exakte Operations- oder Limb-Nennung hat hoechste Prioritaet
        if op_lower in lower_objective:
            score += 0.85
            reasons.append(f"exact_op={operation}")

        synonyms = _OP_SYNONYMS.get(operation, ())
        syn_hits = [s for s in synonyms if s in lower_objective or s in keywords]
        if syn_hits:
            score += min(0.55, 0.25 + len(syn_hits) * 0.12)
            reasons.append(f"syn={syn_hits[:4]}")

        boosts = _OP_INTENT_BOOST.get(operation, ())
        boost_hits = [b for b in boosts if b in lower_objective]
        if boost_hits:
            score += 0.18
            reasons.append(f"intent={boost_hits[:3]}")

        hay = f"{op_lower} {limb_name.lower()} {description.lower()}"
        kw_hits = [k for k in keywords if k in hay]
        if kw_hits:
            score += min(0.25, len(kw_hits) * 0.08)
            reasons.append(f"kw={kw_hits[:4]}")

        # Domaenen-Affinitaet nur als kleiner Tie-Breaker (nie allein ausloesend!)
        if domain != "general" and (limb_name == domain or op_lower.startswith(f"{domain}.")):
            score += 0.12
            reasons.append(f"domain={domain}")

        if score <= 0.0:
            return 0.0, ""
        # Nur echte Keyword-/Synonym-/Exakt-Treffer werten (verhindert Fehl-Routing)
        if not (op_lower in lower_objective or syn_hits or len(kw_hits) >= 2):
            return 0.0, ""
        if active:
            score += 0.05
        return min(0.99, score), ", ".join(reasons)
