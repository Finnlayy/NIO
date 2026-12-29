"""Protokoll-Helfer fuer Limb-Accessories, die noch nicht im Operations-Register stehen.

Ein Accessory unter ``workspace/limbs/`` laeuft vor seiner Promotion ausserhalb
des Orchestrators. Damit es trotzdem echte Protocol-1.2-Intents und -Results
verwendet, ergaenzt dieses Modul das Operations-Register nur im Speicher um
``<slug>.ping`` und ``<slug>.run``. ``protocol/operations.json`` bleibt unveraendert.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from core.config import NeuConfig
from core.kernel import Kernel, arm_timer
from core.protocol import Intent, Operations, OperationSpec

__all__ = ["accessory_operations", "build_accessory_intent"]


def accessory_operations(config: NeuConfig, slug: str) -> Operations:
    """Liefert das Register plus die beiden Accessory-Operationen (nur im Speicher)."""
    base = Operations.load(config.protocol_dir / "operations.json")
    specs = {name: base.spec(name) for name in base.names()}
    for suffix, risk in (("ping", "none"), ("run", "read")):
        name = f"{slug}.{suffix}"
        specs.setdefault(
            name,
            OperationSpec(name=name, phase=9, risk=risk, requires_elevation="none", params={}, implemented_by=(slug,)),
        )
    return Operations(specs)


def build_accessory_intent(config: NeuConfig, slug: str, operation: str, params: Mapping[str, Any] | None = None) -> Intent:
    """Baut einen validierten Intent mit gestarteter Uhr fuer ein Accessory."""
    kernel = Kernel(config, accessory_operations(config, slug))
    intent = kernel.build_intent(operation=operation, params=params, limb=slug, goal=f"Accessory: {operation}")
    return arm_timer(intent, config=config)
