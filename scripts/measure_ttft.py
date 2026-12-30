#!/usr/bin/env python3
"""Misst die Zeit bis zum ersten Token (TTFT) echter LLM-Provider per Streaming.

Grundlage fuer eine Failover-Schwelle: erst messen, dann festlegen. Jeder Lauf
stellt echte, moeglicherweise kostenpflichtige Anfragen mit festen, unverfaenglichen
Testfragen. Ausgegeben werden nur Zeiten und Fehlercodes, nie Schluessel oder Antworten.

    python3 scripts/measure_ttft.py --provider google --provider arena --runs 20
"""
from __future__ import annotations

import argparse
import http.client
import json
import math
import statistics
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from orchestrator.secret_manager import llm_worker_environment  # noqa: E402

PROMPTS = (
    "Nenne drei Primzahlen.",
    "Was ist die Hauptstadt von Portugal?",
    "Erklaere in einem Satz, was ein Kompass macht.",
    "Uebersetze 'Guten Morgen' ins Englische.",
)
MAX_RUNS = 100


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        return None


def provider_config(provider_id: str) -> dict[str, str]:
    """Dieselbe Aufloesung wie beim Worker; der Aufruf selbst ist die Freigabe des Schluessels."""
    catalog = json.loads((ROOT / "orchestrator" / "provider_catalog.json").read_text(encoding="utf-8"))
    entry = next((p for p in catalog if p["id"] == provider_id), None)
    if entry is None:
        return {"NIO_LLM_ERROR": "unknown_provider"}
    config = llm_worker_environment([entry["secret"], *entry.get("aliases", [])], provider_id=provider_id)
    if config.get("NIO_LLM_PROTOCOL", "openai") != "openai":
        return {"NIO_LLM_ERROR": "protocol_not_supported"}
    return config


def _http_error(status: int) -> str:
    return {401: "auth_failed", 402: "credits_exhausted", 403: "auth_failed", 429: "rate_limited"}.get(status, "upstream_error")


def measure_once(config: dict[str, str], prompt: str, *, max_tokens: int, timeout_s: float) -> dict[str, Any]:
    """Eine gestreamte Anfrage. TTFT zaehlt ab Absenden bis zum ersten sichtbaren Antworttext."""
    body = {"model": config["NIO_LLM_MODEL"], "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens, "temperature": 0, "stream": True}
    request = urllib.request.Request(
        config["NIO_LLM_ENDPOINT"], data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {config['NIO_LLM_API_KEY']}"})
    started = time.perf_counter()
    first: float | None = None
    finished = False  # erst [DONE] oder finish_reason belegt eine vollstaendige Antwort
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=timeout_s) as response:
            for raw in response:
                now = time.perf_counter()
                if now - started > timeout_s:
                    return {"error": "timeout"}
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    finished = True
                    break
                event = json.loads(data)
                if event.get("error"):
                    return {"error": "upstream_error"}
                choices = event.get("choices") or [{}]
                if first is None and (choices[0].get("delta") or {}).get("content"):
                    first = now
                finished = finished or bool(choices[0].get("finish_reason"))
    except urllib.error.HTTPError as error:
        with error:
            return {"error": _http_error(error.code)}
    except TimeoutError:
        return {"error": "timeout"}
    except urllib.error.URLError as error:
        return {"error": "timeout" if isinstance(error.reason, TimeoutError) else "network_error"}
    except (OSError, http.client.HTTPException):
        return {"error": "network_error"}
    except (ValueError, AttributeError, TypeError, LookupError):
        return {"error": "invalid_response"}
    if not finished:
        return {"error": "incomplete_stream"}
    if first is None:
        return {"error": "invalid_response"}
    return {"ttft_ms": (first - started) * 1000, "total_ms": (time.perf_counter() - started) * 1000}


def _stats(values: Sequence[float]) -> dict[str, float] | None:
    if not values:
        return None
    ordered = sorted(values)
    p95 = ordered[math.ceil(0.95 * len(ordered)) - 1]  # Nearest-Rank: immer ein echter Messwert
    return {"median": round(statistics.median(ordered), 1), "p95": round(p95, 1), "max": round(ordered[-1], 1)}


def summarize(samples: Sequence[dict[str, Any]]) -> dict[str, Any]:
    good = [s for s in samples if "error" not in s]
    failed = len(samples) - len(good)
    return {"runs": len(samples), "ok": len(good),
            "errorRate": round(failed / len(samples), 3) if samples else None,
            "errors": dict(Counter(s["error"] for s in samples if "error" in s)),
            "ttftMs": _stats([s["ttft_ms"] for s in good]), "totalMs": _stats([s["total_ms"] for s in good])}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--provider", action="append", required=True, help="ID aus provider_catalog.json, mehrfach moeglich")
    parser.add_argument("--runs", type=int, default=20, help=f"Anfragen je Provider, 1 bis {MAX_RUNS}")
    parser.add_argument("--max-tokens", type=int, default=256, help="Obergrenze der Antwort je Anfrage, 16 bis 4096")
    parser.add_argument("--timeout", type=float, default=20.0, help="Sekunden je Anfrage, wie beim Worker")
    parser.add_argument("--pause", type=float, default=1.0, help="Sekunden zwischen den Runden, schont Ratenlimits")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    if not 1 <= args.runs <= MAX_RUNS or not 16 <= args.max_tokens <= 4096 or args.timeout <= 0 or args.pause < 0:
        parser.error("runs, max-tokens, timeout oder pause ausserhalb des erlaubten Bereichs")
    try:
        configs = {provider: provider_config(provider) for provider in dict.fromkeys(args.provider)}
    except ValueError as error:
        print(json.dumps({"ok": False, "error": str(error)}))
        return 1
    ready = {provider: config for provider, config in configs.items() if "NIO_LLM_ERROR" not in config}
    samples: dict[str, list[dict[str, Any]]] = {provider: [] for provider in ready}
    # Rundenweise abwechselnd, damit Tageszeit und Netz alle Provider gleich treffen.
    for run in range(args.runs if ready else 0):
        if run:
            time.sleep(args.pause)
        for provider, config in ready.items():
            samples[provider].append(measure_once(config, PROMPTS[run % len(PROMPTS)], max_tokens=args.max_tokens, timeout_s=args.timeout))
    report: dict[str, Any] = {"at": datetime.now(UTC).isoformat(), "maxTokens": args.max_tokens, "timeoutS": args.timeout, "providers": {}}
    for provider, config in configs.items():
        report["providers"][provider] = (
            {"model": config["NIO_LLM_MODEL"], **summarize(samples[provider])} if provider in ready
            else {"error": config["NIO_LLM_ERROR"]})
    text = json.dumps(report, indent=2, ensure_ascii=False)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0 if len(ready) == len(configs) and all(r.get("ok") for r in report["providers"].values()) else 2


if __name__ == "__main__":
    raise SystemExit(main())
