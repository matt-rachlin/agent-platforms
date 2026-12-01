from __future__ import annotations

from typing import Any

from pydantic import Field

from punty.domain import StrictModel
from punty.models.base import ChatMessage


class ContextSource(StrictModel):
    source_id: str
    source_type: str
    reference: str
    title: str
    content: str
    trust: str = "workspace"
    instruction_authority: str = "content_only"
    token_estimate: int = 0
    transformations: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class ContextManifest(StrictModel):
    schema_version: int = 1
    context_id: str
    workspace_id: str
    run_id: str
    agent_instance_id: str
    model_profile: str
    max_input_tokens: int
    reserved_output_tokens: int
    total_estimated_tokens: int
    sources: list[ContextSource]
    omitted_sources: list[dict[str, Any]] = Field(default_factory=list)
    created_at: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class ContextAssembly(StrictModel):
    """A manifest and the exact prompt it describes.

    ``messages`` is what the caller must hand to the model gateway. Every byte in
    it is enumerated by ``manifest.sources``, so the manifest is the authoritative
    record of what entered inference rather than a partial annotation of it.
    """

    manifest: ContextManifest
    messages: list[ChatMessage]
    #: Losses inflicted on a *mandatory* source to make the prompt fit — today only the
    #: operator message, whose middle can be elided. Empty is the normal case. A
    #: non-empty list means the model did not read everything the operator wrote, so the
    #: turn that follows must not be reported as a plain success.
    degradations: list[dict[str, Any]] = Field(default_factory=list)

    @property
    def instruction_degraded(self) -> bool:
        return bool(self.degradations)
