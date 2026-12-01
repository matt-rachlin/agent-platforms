"""Probe authoritative model facts from a provider rather than trusting a catalog.

``context_tokens`` on a catalog entry is whatever an operator typed — 32 000 for a
model whose real window is 40 960, in the case this module was written for. Routing
eligibility and the context budget both depend on that number being true, so the facts
that decide them are read from the provider.
"""

from __future__ import annotations

from dataclasses import dataclass

from punty.models.base import ModelCatalogEntry
from punty.models.providers.ollama import OllamaProvider


@dataclass(frozen=True, slots=True)
class ContextWindowProbe:
    """What a provider reports about one model's context window."""

    #: Total window the provider declares for the model.
    total_tokens: int
    #: Concurrent sequences that window is divided between.
    slots: int
    #: What one request may therefore occupy.
    usable_tokens: int


async def probe_ollama_context_window(
    provider: OllamaProvider,
    model: str,
    *,
    measure_slots: bool = True,
    known_slots: int | None = None,
) -> ContextWindowProbe | None:
    """Read a model's real window, and how much of it one request gets.

    Returns ``None`` when the provider does not report a window, so the caller keeps
    whatever the operator declared rather than replacing a guess with a zero.

    ``measure_slots`` runs a second, small inference probe. It is worth it once per
    route: the slot divisor is what separates a loaded 40 960-token window from the
    20 480 tokens a request can actually use.
    """

    details = await provider.show_model(model)
    total = OllamaProvider.declared_context_length(details)
    if total <= 0:
        return None
    if known_slots is not None and known_slots > 0:
        slots = known_slots
    elif measure_slots:
        slots = await provider.probe_context_slots(model)
    else:
        slots = 1
    return ContextWindowProbe(
        total_tokens=total, slots=slots, usable_tokens=max(1, total // max(1, slots))
    )


def apply_context_window(
    entry: ModelCatalogEntry, probe: ContextWindowProbe | None
) -> ModelCatalogEntry:
    """Record a probe on a catalog entry, leaving the declared value visible.

    ``context_tokens`` is deliberately not overwritten. Keeping the operator's figure
    next to the probed one is what lets the models view show that a route was declared
    at 32 000 and measured at 20 480 per request.
    """

    if probe is None:
        return entry
    return entry.model_copy(
        update={
            "discovered_context_tokens": probe.total_tokens,
            "context_slots": probe.slots,
        }
    )


__all__ = ["ContextWindowProbe", "apply_context_window", "probe_ollama_context_window"]
