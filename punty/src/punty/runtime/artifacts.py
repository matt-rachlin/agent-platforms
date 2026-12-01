"""Promote model-generated fenced files into the immutable artifact store."""

import json
import re

import jsonschema

from punty.artifacts.store import ArtifactStore
from punty.artifacts.widgets import WIDGET_MEDIA_TYPE, validate_widget_manifest
from punty.events.journal import EventJournal
from punty.events.models import Actor, AggregateRef, EventAppend

_KINDS = {
    "html": ("html", "text/html"),
    "css": ("css", "text/css"),
    "javascript": ("js", "text/javascript"),
    "js": ("js", "text/javascript"),
    "json": ("json", "application/json"),
    "svg": ("svg", "image/svg+xml"),
    "markdown": ("md", "text/markdown"),
    "widget": ("widget.json", WIDGET_MEDIA_TYPE),
}


async def capture_response_artifacts(
    *,
    content: str,
    workspace_id: str,
    run_id: str,
    turn_id: str,
    agent_instance_id: str,
    correlation_id: str,
    artifacts: ArtifactStore,
    journal: EventJournal,
) -> list[str]:
    artifact_ids: list[str] = []
    blocks = re.findall(r"```([a-zA-Z0-9_-]+)\s*\n(.*?)```", content, re.DOTALL)
    for index, (language, body) in enumerate(blocks, start=1):
        kind = _KINDS.get(language.lower())
        if kind is None or not body.strip():
            continue
        extension, media_type = kind
        if media_type == WIDGET_MEDIA_TYPE:
            try:
                validate_widget_manifest(json.loads(body))
            except (TypeError, ValueError, jsonschema.ValidationError, jsonschema.SchemaError):
                continue
        name = f"response-{turn_id[-8:].lower()}-{index}.{extension}"
        artifact = artifacts.put_bytes(
            workspace_id=workspace_id,
            run_id=run_id,
            name=name,
            media_type=media_type,
            content=body.strip().encode("utf-8"),
            metadata={
                "source": "model_response",
                "turn_id": turn_id,
                "agent_instance_id": agent_instance_id,
                "language": language.lower(),
            },
        )
        artifact_ids.append(artifact.id)
        await journal.append(
            EventAppend(
                event_kind="artifact.created",
                workspace_id=workspace_id,
                run_id=run_id,
                turn_id=turn_id,
                agent_instance_id=agent_instance_id,
                aggregate=AggregateRef(type="artifact", id=artifact.id),
                actor=Actor(type="agent", id=agent_instance_id),
                payload=artifact.model_dump(mode="json", exclude={"storage_path"}),
                correlation_id=correlation_id,
            )
        )
    return artifact_ids
