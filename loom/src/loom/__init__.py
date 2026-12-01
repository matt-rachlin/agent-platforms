"""Loom — event-sourced lab agent platform (Slices 0-3 + Mode-B pipelines)."""

from loom.artifacts import ArtifactRef, ArtifactStore
from loom.bus import Bus
from loom.container import (
    build_pipeline_command,
    build_runtime_command,
    pipeline_image_tag,
    run_container_command,
)
from loom.control_server import ControlSurface, build_server
from loom.events import Event, EventType
from loom.pipeline import (
    CloudBudget,
    PipelineContext,
    PipelineRegistry,
    PipelineResult,
    PipelineSpec,
    PipelineStatus,
    Resources,
)
from loom.pipeline_run import run_pipeline
from loom.store import EventStore, RunState, RunStatus, RunSummary
from loom.worker import AgentSpec, ListSink, LiteLLMClient, StubLLM, run_worker

__all__ = [
    "AgentSpec",
    "ArtifactRef",
    "ArtifactStore",
    "Bus",
    "CloudBudget",
    "ControlSurface",
    "Event",
    "EventStore",
    "EventType",
    "ListSink",
    "LiteLLMClient",
    "PipelineContext",
    "PipelineRegistry",
    "PipelineResult",
    "PipelineSpec",
    "PipelineStatus",
    "Resources",
    "RunState",
    "RunStatus",
    "RunSummary",
    "StubLLM",
    "build_pipeline_command",
    "build_runtime_command",
    "build_server",
    "pipeline_image_tag",
    "run_container_command",
    "run_pipeline",
    "run_worker",
]
