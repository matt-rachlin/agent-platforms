"""Reconstruct model chat history from the canonical event journal."""

import json

from punty.events.models import EventEnvelope
from punty.models.base import ChatMessage
from punty.tools.models import ToolManifest

_ARTIFACT_GUIDANCE = """

Rich artifacts:
The Harness captures a fenced `html` block as a sandboxed rendered document in the
conversation. Use it when the operator asks for an HTML artifact; do not merely explain
that they can save the code. The frame has no network access. For an operator decision,
emit a fenced `widget` block containing a schemaVersion 1 `choice-grid` manifest with a
title, JSON Schema `stateSchema`, matching `initialState`, and `presentation` containing
selectionMode, stateKey, submitLabel, and at least two `{id,label}` options. The host will
render trusted controls, persist draft interactions, and send committed state back as an
operator turn. Use fenced source only when a real artifact adds value.
"""


def system_prompt_with_tools(
    system_prompt: str, manifests: list[ToolManifest], granted_tools: set[str]
) -> str:
    """Tell the model the truth about its governed runtime capabilities."""
    available = [
        manifest for manifest in manifests if manifest.enabled and manifest.name in granted_tools
    ]
    if not available:
        return system_prompt + _ARTIFACT_GUIDANCE
    catalog = "\n".join(f"- {manifest.name}: {manifest.description}" for manifest in available)
    return (
        f"{system_prompt}\n\n"
        "Runtime capabilities:\n"
        "You are operating inside Punty, not as a text-only model. The "
        "following governed tools are available under your active agent grants. "
        "Their use is mediated by policy, approvals, and the current execution mode. "
        "Do not claim that you lack filesystem, execution, memory, or agent tools when "
        "they appear in this catalog. Describe limitations precisely.\n"
        f"{catalog}"
        f"{_ARTIFACT_GUIDANCE}"
    )


def conversation_messages(
    events: list[EventEnvelope],
    *,
    system_prompt: str,
    root_agent_id: str,
    max_messages: int = 40,
) -> list[ChatMessage]:
    """Return ordered user/root-assistant messages, bounded for model context."""
    history: list[ChatMessage] = []
    for event in events:
        if event.event_kind == "artifact.state_committed":
            artifact_id = str(event.payload.get("artifact_id", "artifact"))
            committed = json.dumps(event.payload.get("state", {}), ensure_ascii=False)
            history.append(
                ChatMessage(
                    role="user",
                    content=f"The operator submitted interactive artifact {artifact_id}: {committed}",
                )
            )
            continue
        content = event.payload.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        if event.event_kind == "turn.started" and event.actor.type == "operator":
            history.append(ChatMessage(role="user", content=content))
        elif event.event_kind == "agent.message_sent" and event.actor.id == root_agent_id:
            history.append(ChatMessage(role="assistant", content=content))
    return [ChatMessage(role="system", content=system_prompt), *history[-max_messages:]]
