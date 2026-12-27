"""Manas: Ciel // E.D.I.T.H. // L.I.L.I.T.H. — kanonische Laufzeit-Vertraege.

Dieses Modul ist bewusst rein (nur Stdlib + ``apollo.ciel.models``) und kennt
weder ``orchestrator`` noch ``core`` noch ``workspace``. Es definiert die
Vertraege fuer den vierstufigen Arbeitszyklus:

1. **ROUGE** (Analyse & RGCCO-Triage): Zerlegt das Problem in Ziel, Domäne,
   Stichwoerter, benoetigte Faehigkeiten und Non-Goals.
2. **BLANCHE** (Recherche & Grounding): Bewertet alle verfuegbaren Optionen
   (aktive Limbs, Toolbox-Katalog, Ciel-Cold-Storage, verifizierte Accessories).
3. **NOIR** (Blast-Radius & Fail-Closed-Gate): Klassifiziert das Risiko
   (``green`` / ``yellow`` / ``red``) und blockiert unsichere Pfade — insbesondere
   gesprochene Freigaben oder geplante Limbs.
4. **JAUNE** (Ausfuehrung oder Limb-Synthese): Nutzt den passenden aktiven Limb
   oder delegiert bei fehlender Faehigkeit an die Limb-Factory, damit das neue
   Accessory sauber verifiziert in den Bestand aufgenommen wird.

Dual-Kernel:
* ``EDITH``: primaerer, deterministischer Systems- und Workflow-Kernel.
* ``LILITH``: Fallback-Kernel fuer fehlende Faehigkeiten, Limb-Synthese und
  komplexe Diagnose-/Spezialfaelle.
"""

from __future__ import annotations

import re
from typing import Any, Literal

from .models import BaseModel, Field

KernelId = Literal["EDITH", "LILITH"]
PrimordialRole = Literal["ROUGE", "BLANCHE", "NOIR", "JAUNE"]
BlastRadius = Literal["green", "yellow", "red"]
ResolutionDecision = Literal["use_existing_limb", "create_new_limb", "blocked"]
StepStatus = Literal["ok", "skipped", "blocked", "created", "failed"]

#: Gesprochene oder getippte Freigabemuster — Sprache darf niemals freigeben.
VOICE_APPROVAL_RE = re.compile(
    r"^\s*(?:/|slash\s+|schrägstrich\s+)?(?:approve|deny|freigeben|genehmigen|ablehnen)\b",
    re.IGNORECASE,
)

#: Stoppwoerter (DE/EN) fuer die deterministische Stichwort-Extraktion.
_STOPWORDS = frozenset(
    {
        "der", "die", "das", "ein", "eine", "einen", "einem", "einer", "und", "oder",
        "aber", "ist", "sind", "war", "kann", "kannst", "mir", "mich", "dir", "dich",
        "wir", "ich", "du", "es", "er", "sie", "im", "in", "an", "am", "auf", "aus",
        "zu", "zum", "zur", "mit", "fuer", "für", "von", "nach", "mal", "bitte", "wie",
        "was", "wo", "wer", "warum", "wann", "alle", "alles", "den", "dem", "des",
        "noch", "nur", "schon", "jetzt", "so", "bei", "bis", "ueber", "über", "unter",
        "the", "and", "for", "with", "that", "this", "from", "are", "was", "were",
        "can", "could", "would", "should", "have", "has", "had", "not", "but", "into",
        "about", "what", "when", "where", "which", "who", "how", "why", "please", "me",
        "you", "your", "our", "all", "any", "new", "run", "use", "get", "check", "show",
    }
)

#: Domaenen-Hinweise fuer die schnelle, LLM-freie Triage (ROUGE).
_DOMAIN_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("vault", ("vault", "obsidian", "notiz", "notizen", "note", "notes", "speicher", "memory", "suche", "such", "find", "recall")),
    ("trading", ("trading", "sigma", "backtest", "lake", "parquet", "candle", "btc", "eth", "sol", "market", "markt", "kurs")),
    ("speech", ("speech", "sprache", "transcribe", "transkript", "audio", "whisper", "dictat", "diktat", "mikro")),
    ("filesystem", ("datei", "dateien", "file", "files", "ordner", "dir", "folder", "read", "write", "patch", "liste", "list")),
    ("rea", ("rea", "reverse", "binary", "bundle", "decompile", "inspect", "analys")),
    ("toolbox", ("toolbox", "werkzeug", "werkzeuge", "katalog", "catalog", "tool", "tools", "capability", "capabilities", "limb", "limbs")),
    ("echo", ("ping", "echo", "status", "health", "lebenszeichen", "test", "noop", "simulate", "diag")),
    ("openmanus", ("openmanus", "browser", "webseite", "website", "scrape")),
)


def tokenize_objective(text: str) -> list[str]:
    """Extrahiert normalisierte, eindeutige Schluesselwoerter aus dem Auftrag."""
    raw_tokens = re.findall(r"[a-zA-Z0-9äöüÄÖÜß_.-]{2,}", (text or "").lower())
    out: list[str] = []
    seen: set[str] = set()
    for token in raw_tokens:
        clean = token.strip("._-")
        if not clean or len(clean) < 2 or clean in _STOPWORDS:
            continue
        if clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


class PrimordialStep(BaseModel):
    """Ein auditierbarer Schritt eines der vier Primordials."""

    role: PrimordialRole
    status: StepStatus
    summary: str
    evidence: list[str] = Field(default_factory=list)
    duration_ms: int = 0


class ProblemAnalysis(BaseModel):
    """Ergebnis von ROUGE: strukturierte Analyse & RGCCO-Triage."""

    objective: str
    domain: str
    intent_keywords: list[str] = Field(default_factory=list)
    required_capabilities: list[str] = Field(default_factory=list)
    non_goals: list[str] = Field(default_factory=list)
    suggested_kernel: KernelId = "EDITH"
    blast_radius: BlastRadius = "green"
    is_approval_command: bool = False
    wants_new_limb: bool = False
    source: str = "typed"


class CapabilityOption(BaseModel):
    """Eine von BLANCHE recherchierte Loesungsoption (Limb / Tool / Accessory)."""

    source: str  # "limb_registry" | "accessory" | "toolbox_catalog" | "ciel_cold_storage"
    identifier: str
    limb: str = ""
    operation: str = ""
    score: float = 0.0
    active: bool = False
    executable: bool = False
    risk: str = "none"
    requires_elevation: str = "none"
    blast_radius: BlastRadius = "green"
    description: str = ""
    reason: str = ""


class CreatedAccessorySpec(BaseModel):
    """Nachweis eines neu synthetisierten und verifizierten Limb-Accessories."""

    limb_name: str
    operation: str
    entrypoint: str
    test_path: str
    manifest_path: str
    description: str
    verified: bool = False
    verification_note: str = ""
    promotion_required: bool = True
    registry_patch: dict[str, Any] = Field(default_factory=dict)
    operations_patch: dict[str, Any] = Field(default_factory=dict)


class ManasExecutionReport(BaseModel):
    """Strukturierter End-to-End-Bericht der Bruecke Apollo -> Ciel -> Orchestrator."""

    ok: bool
    kernel: KernelId = "EDITH"
    decision: ResolutionDecision
    analysis: ProblemAnalysis
    research_options: list[CapabilityOption] = Field(default_factory=list)
    chosen_option: CapabilityOption | None = None
    blast_radius: BlastRadius = "green"
    blocked_reason: str = ""
    path: str = ""  # "system1_bypass" | "system2_jit" | "orchestrator_limb" | "limb_factory" | "noir_blocked"
    tool_calls: list[str] = Field(default_factory=list)
    result: Any = None
    created_accessory: CreatedAccessorySpec | None = None
    primordial_trace: list[PrimordialStep] = Field(default_factory=list)
    final_answer: str = ""
    model: str = ""
    provider: str = ""
    elapsed_ms: int = 0


def classify_blast_radius(risk: str, requires_elevation: str = "none") -> BlastRadius:
    """Ordnet Risiko & Elevation dem dreistufigen Noir-Blast-Radius zu."""
    r = (risk or "none").lower()
    elev = (requires_elevation or "none").lower()
    if r in {"destructive", "high", "external"} or elev not in {"", "none"}:
        return "red"
    if r == "write":
        return "yellow"
    return "green"


def is_voice_approval_attempt(text: str) -> bool:
    """Prueft, ob ein Text versucht, eine Freigabe/Ablehnung auszusprechen."""
    return bool(VOICE_APPROVAL_RE.match(text or ""))


def analyse_problem_deterministic(
    text: str,
    *,
    kernel: KernelId | None = None,
    source: str = "typed",
) -> ProblemAnalysis:
    """Deterministische ROUGE-Triage (0 Tokens, kein LLM noetig)."""
    clean = (text or "").strip()
    lower = clean.lower()
    keywords = tokenize_objective(clean)
    approval_attempt = is_voice_approval_attempt(clean)

    # Domaene per Keyword-Treffer bestimmen
    best_domain = "general"
    best_hits = 0
    matched_caps: list[str] = []
    for domain, terms in _DOMAIN_HINTS:
        hits = sum(1 for term in terms if term in lower or term in keywords)
        if hits > 0:
            matched_caps.append(domain)
        if hits > best_hits:
            best_hits = hits
            best_domain = domain

    # Expliziter Hinweis, dass eine neue Faehigkeit / ein neuer Limb gebaut werden soll
    wants_new_limb = bool(
        re.search(
            r"\b(new limb|create a limb|build a limb|neuen? limb|limb erstellen|limb bauen|accessory|neues werkzeug|new tool)\b",
            lower,
        )
    )

    # Vorlaeufiger Blast-Radius aus der Anfrage (Noir verfeinert gegen echtes Operations-Register)
    if approval_attempt or re.search(r"\b(delete|loesch|lösch|rm\b|drop\b|shell\.exec|repo_write|trade|order|buy|sell|kauf|verkauf)\b", lower):
        radius: BlastRadius = "red"
    elif re.search(r"\b(write|save|capture|speicher|notier|create|erstell|patch|update|compact|install|start|stop)\b", lower):
        radius = "yellow"
    else:
        radius = "green"

    suggested_kernel: KernelId = kernel or ("LILITH" if (wants_new_limb or best_domain in {"rea", "openmanus"}) else "EDITH")

    non_goals = [
        "Keine Live-Order-Ausfuehrung (Trading bleibt paper-only).",
        "Keine Freigabe ueber Sprache (Approvals bleiben typed-only).",
        "Keine Umgehung von human_only_globs / Constitution Guard.",
    ]
    return ProblemAnalysis(
        objective=clean,
        domain=best_domain,
        intent_keywords=keywords[:20],
        required_capabilities=matched_caps or [best_domain],
        non_goals=non_goals,
        suggested_kernel=suggested_kernel,
        blast_radius=radius,
        is_approval_command=approval_attempt,
        wants_new_limb=wants_new_limb,
        source=source,
    )


__all__ = [
    "VOICE_APPROVAL_RE",
    "BlastRadius",
    "CapabilityOption",
    "CreatedAccessorySpec",
    "KernelId",
    "ManasExecutionReport",
    "PrimordialRole",
    "PrimordialStep",
    "ProblemAnalysis",
    "ResolutionDecision",
    "StepStatus",
    "analyse_problem_deterministic",
    "classify_blast_radius",
    "is_voice_approval_attempt",
    "tokenize_objective",
]
