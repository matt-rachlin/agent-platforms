from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from typing import Any, Literal

from pydantic import Field

from punty.domain import ReasoningEffort, StrictModel


class ChatMessage(StrictModel):
    role: Literal["system", "user", "assistant", "tool"]
    content: str
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    # Opaque signed reasoning/thought state is required by some providers when a
    # tool call continues.  It is kept only in-memory for the next call and is
    # excluded from event/request serialization so hidden reasoning is not logged.
    provider_state: dict[str, Any] = Field(default_factory=dict, exclude=True)


class ModelRequirements(StrictModel):
    modalities: set[str] = Field(default_factory=lambda: {"text"})
    capabilities: set[str] = Field(default_factory=set)
    min_context_tokens: int = 8_000
    privacy_class: str = "workspace"
    max_cost_usd: float | None = None
    max_latency_ms: int | None = None
    local_only: bool = False
    provider_allow: set[str] = Field(default_factory=set)
    provider_deny: set[str] = Field(default_factory=set)
    # Exact model allowlist used by bounded platform invocations such as Skills.
    # Entries may be a model name or a provider-qualified ``provider/model`` or
    # ``provider:model`` reference.  An empty set preserves ordinary routing.
    model_allow: set[str] = Field(default_factory=set)


class ModelRequest(StrictModel):
    request_id: str
    workspace_id: str
    run_id: str
    agent_instance_id: str
    profile: str
    messages: list[ChatMessage]
    tools: list[dict[str, Any]] = Field(default_factory=list)
    response_schema: dict[str, Any] | None = None
    requirements: ModelRequirements = Field(default_factory=ModelRequirements)
    metadata: dict[str, Any] = Field(default_factory=dict)
    reasoning_effort: ReasoningEffort | None = None


class ModelUsage(StrictModel):
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0


class ModelToolCall(StrictModel):
    """Provider-neutral function call proposed by a model.

    Provider payloads vary enough that retaining a parse error is important.  A
    malformed call is never executed, but the runtime can still return a useful tool
    error to the model instead of silently dropping the request.
    """

    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    parse_error: str | None = None


class ModelResponse(StrictModel):
    request_id: str
    provider: str
    model: str
    content: str
    finish_reason: str = "stop"
    usage: ModelUsage = Field(default_factory=ModelUsage)
    latency_ms: int = 0
    tool_calls: list[ModelToolCall] = Field(default_factory=list)
    route_explanation: list[str] = Field(default_factory=list)
    raw_metadata: dict[str, Any] = Field(default_factory=dict)
    # See ``ChatMessage.provider_state``.  This is intentionally not part of the
    # canonical model completion payload.
    provider_state: dict[str, Any] = Field(default_factory=dict, exclude=True)


class ModelCatalogEntry(StrictModel):
    provider: str
    model: str
    profiles: set[str]
    modalities: set[str] = Field(default_factory=lambda: {"text"})
    capabilities: set[str] = Field(default_factory=set)
    #: Operator-declared window. A hand-entered figure, so it is only the fallback:
    #: :attr:`effective_context_tokens` prefers a probed value when one exists.
    context_tokens: int = 32_000
    #: Total window the provider reports for this exact model — Ollama's
    #: ``/api/show`` ``*.context_length``. ``None`` until a probe has proved it.
    discovered_context_tokens: int | None = None
    #: How many concurrent sequences the provider divides that window between. Ollama
    #: splits a runner's loaded context across ``OLLAMA_NUM_PARALLEL`` slots, so a
    #: model loaded at 40960 serves 20480 tokens per request when this is 2. Measured
    #: by probing, never assumed.
    context_slots: int = 1
    #: The window the provider reports it *actually loaded* — Ollama's ``/api/ps``
    #: ``context_length``. Ollama shrinks ``num_ctx`` under VRAM pressure without an
    #: error, so a route asking for 40 960 can be served by a runner holding 6 850 and
    #: truncate every prompt in silence. ``None`` until a call has been made and the
    #: daemon has been asked what it did.
    #:
    #: This caps :attr:`effective_context_tokens` but deliberately does *not* lower
    #: :attr:`provider_context_request`: the route keeps asking for its full window, so
    #: a daemon that shrank under transient pressure lifts the cap by itself once the
    #: pressure is gone. A cap that fed back into the request would be permanent.
    loaded_context_tokens: int | None = None
    local: bool = False
    enabled: bool = True
    healthy: bool = True
    cost_input_per_million: float = 0.0
    cost_output_per_million: float = 0.0
    priority: int = 100
    metadata: dict[str, Any] = Field(default_factory=dict)

    @property
    def advertised_context_tokens(self) -> int:
        """The window the *model* supports, ignoring how a deployment divides it.

        This is what ``min_context_tokens`` is asking about: it selects a class of
        model, and a model does not become a different model because the daemon serving
        it runs two sequences. Budgeting uses :attr:`effective_context_tokens` instead,
        which is what one request really gets.
        """

        discovered = self.discovered_context_tokens
        if discovered is not None and discovered > 0:
            return discovered
        return self.context_tokens

    @property
    def effective_context_tokens(self) -> int:
        """Tokens one request may actually occupy on this route.

        This — not :attr:`context_tokens` — is what routing eligibility and context
        budgeting must use. A declared figure is an operator's guess; a discovered one
        is what the provider reports, divided by the sequence slots it serves it
        through; and a *loaded* one is what the daemon actually gave us, which is the
        only figure that survives contact with a card that was too full to honour the
        request.
        """

        intended = self._intended_context_tokens
        loaded = self.loaded_context_tokens
        if loaded is not None and loaded > 0:
            return max(1, min(intended, loaded // max(1, self.context_slots)))
        return intended

    @property
    def _intended_context_tokens(self) -> int:
        """What one request gets if the provider honours the whole request."""

        discovered = self.discovered_context_tokens
        if discovered is not None and discovered > 0:
            return max(1, discovered // max(1, self.context_slots))
        return self.context_tokens

    @property
    def context_window_source(self) -> str:
        """Where :attr:`effective_context_tokens` came from, for operator display."""

        loaded = self.loaded_context_tokens
        if (
            loaded is not None
            and loaded > 0
            and loaded // max(1, self.context_slots) < self._intended_context_tokens
        ):
            return "provider_loaded_less_than_requested"
        if self.discovered_context_tokens is not None and self.discovered_context_tokens > 0:
            return "provider_probe"
        return "operator_declared"

    @property
    def provider_context_request(self) -> int:
        """The window size to ask the provider to load.

        Scaled back up by the slot count, because a provider that divides its loaded
        context between sequences must be asked for the whole thing to give one
        request :attr:`effective_context_tokens`.

        Built from the *intended* window, never from the observed cap: a route that
        lowered its own request to match a shrunken load could never ask for its full
        window again, so one moment of VRAM pressure would shrink it permanently.
        """

        return self._intended_context_tokens * max(1, self.context_slots)


class ModelProvider(ABC):
    name: str

    @abstractmethod
    async def invoke(self, entry: ModelCatalogEntry, request: ModelRequest) -> ModelResponse:
        raise NotImplementedError

    async def stream(self, entry: ModelCatalogEntry, request: ModelRequest) -> AsyncIterator[str]:
        response = await self.invoke(entry, request)
        yield response.content

    @abstractmethod
    async def health(self) -> dict[str, Any]:
        raise NotImplementedError
