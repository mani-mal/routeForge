from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from typing import AsyncIterator, Protocol

from pydantic import BaseModel, Field

from app.config.schema import PriceCfg
from app.models import GenerationResult, Message


class DispatchMarker:
    """B147: whether a backend has actually made its provider call. The
    gateway installs one per stream (`DISPATCH_MARKER`); a backend that
    declares `marks_dispatch = True` calls `mark_dispatched()` immediately
    before awaiting the provider. A local error raised while the marker is
    unset happened before anything was sent."""

    __slots__ = ("dispatched",)

    def __init__(self) -> None:
        self.dispatched = False


#: B147: the current stream's marker. Read by the backend only at the moment
#: it dispatches (the same `__anext__` in which the gateway set it), so a
#: later iteration in another task does not need the variable.
DISPATCH_MARKER: ContextVar[DispatchMarker | None] = ContextVar(
    "routeforge_dispatch_marker", default=None)


def mark_dispatched() -> None:
    """B147: call immediately before awaiting the provider call."""
    marker = DISPATCH_MARKER.get()
    if marker is not None:
        marker.dispatched = True


def count_tokens(text: str | None) -> int:
    # `text or ""`: a tool-calling round-trip carries messages whose content is
    # None (an assistant turn that only requested tools), and every token-count
    # call site funnels through here — coercing None once keeps them all safe.
    return max(1, len(text or "") // 4)


# Per-tier modeled latency, used ONLY by the deterministic test fake
# (tests/_litellm_fake.py's _DeterministicLiteLLM.generate) so a given tier
# gets a stable, non-zero latency in tests. The real LiteLLMBackend.generate
# measures actual wall-clock latency instead. This table is the single
# source the fake reads; production never uses it.
#
# Deliberately NOT the same numbers as app/config/schema.py::SignalsCfg
# .tier_latency_ms (200/500/1000, the production unmeasured-fallback table) --
# this one's `frontier` is 2000, not 1000. Test-only and production tables,
# on purpose; do not "fix" the discrepancy by making them match (spec §9).
TIER_LATENCY_MS = {"cheap": 200.0, "mid": 500.0, "frontier": 2000.0}


def seeded_latency_ms(tier: str) -> float:
    return TIER_LATENCY_MS.get(tier, 500.0)


class BackendHealth(BaseModel):
    ok: bool
    detail: str = ""
    models: list[str] = Field(default_factory=list)


@dataclass
class StreamChunk:
    """One item off a backend token stream (step 8, real streaming path).

    Exactly one of ``delta`` (a text token), ``tool_calls_delta`` (a list of
    OpenAI-shaped tool-call fragments ``{index, id?, type?, function:
    {name?, arguments?}}`` exactly as received) or ``final`` (the terminal
    chunk carrying the completed ``GenerationResult``) is set. The terminal chunk's ``GenerationResult`` has
    ``confidence=None`` -- logprobs are unavailable while streaming -- and its
    ``cost_usd`` is priced from ``pricing.yaml`` (never litellm.completion_cost),
    exactly like the non-streaming ``generate()`` path.

    ``reasoning_tokens`` (B146) is a content-free COUNT of the reasoning
    (``reasoning_content``) tokens the provider streamed with this chunk --
    never the reasoning text, which is not forwarded. A chunk may carry none
    of ``delta``/``tool_calls_delta``/``final`` -- a *progress* chunk -- when
    the provider sent something billable but not visible: the stream's first
    raw chunk (e.g. role-only), or reasoning before any text. Consumers
    forward nothing for it; the gateway meters it.
    """
    delta: str | None = None
    tool_calls_delta: list[dict] | None = None
    final: GenerationResult | None = None
    reasoning_tokens: int = 0


class InferenceBackend(Protocol):
    name: str

    async def generate(self, model: str, messages: list[Message], price: PriceCfg,
                        tier: str, hint: dict,
                        tools: list[dict] | None = None,
                        tool_choice: str | dict | None = None,
                        params: dict | None = None) -> GenerationResult: ...

    def generate_stream(self, model: str, messages: list[Message], price: PriceCfg,
                        tier: str, hint: dict,
                        tools: list[dict] | None = None,
                        tool_choice: str | dict | None = None,
                        params: dict | None = None) -> AsyncIterator[StreamChunk]:
        """Real token streaming (step 8). Yields token-delta ``StreamChunk``s in
        order, then exactly one terminal ``StreamChunk`` carrying ``final``.
        Mirrors ``generate()``'s call construction but with ``stream=True`` and
        no logprobs (so ``final.confidence`` is None)."""
        ...

    async def health(self) -> BackendHealth: ...


class GuardCallBackend(Protocol):
    """What the content guard needs from a backend (step 2): `generate` for the
    LLM judge (a routable chat model) and `generate_guard` for a chat-protocol
    classifier on an onboarded `role=guard` row, which `generate` cannot
    resolve by design (guard rows are never in the routable pool)."""

    async def generate(self, model: str, messages: list[Message], price: PriceCfg,
                        tier: str, hint: dict,
                        tools: list[dict] | None = None,
                        tool_choice: str | dict | None = None,
                        params: dict | None = None) -> GenerationResult: ...

    async def generate_guard(self, model: str, messages: list[Message],
                             price: PriceCfg, *,
                             params: dict | None = None) -> GenerationResult: ...
