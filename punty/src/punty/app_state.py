from __future__ import annotations

from dataclasses import dataclass

from punty.agents.factory import AgentFactory
from punty.agents.registry import AgentRegistry
from punty.artifacts.store import ArtifactStore
from punty.config import Settings
from punty.context.engine import ContextEngine
from punty.control.service import ControlService
from punty.events.hub import EventHub
from punty.events.journal import EventJournal
from punty.events.vocabulary import EventVocabulary
from punty.execution.manager import ExecutionManager
from punty.hooks.service import HookService
from punty.integrations.nats import NatsOutboxRelay
from punty.memory.lance import LanceMemoryIndex
from punty.memory.store import MemoryStore
from punty.messaging.service import AgentMessageBus
from punty.models.gateway import ModelGateway
from punty.policy.engine import PolicyEngine
from punty.runtime import RuntimeAdapter
from punty.scheduling.runner import ScheduleRunner
from punty.scheduling.service import ScheduleService
from punty.skills.platform import SkillPlatform
from punty.store.base import SqlStore
from punty.tools.broker import ToolBroker
from punty.tools.platform import ToolPlatformService
from punty.tools.registry import ToolRegistry
from punty.workspace.git_service import GitWorkspaceService
from punty.workspace.manager import WorkspaceManager


@dataclass(slots=True)
class AppState:
    settings: Settings
    store: SqlStore
    vocabulary: EventVocabulary
    hub: EventHub
    journal: EventJournal
    hooks: HookService
    workspace: WorkspaceManager
    git: GitWorkspaceService
    artifacts: ArtifactStore
    memory: MemoryStore
    memory_index: LanceMemoryIndex
    nats: NatsOutboxRelay
    messaging: AgentMessageBus
    context: ContextEngine
    policy: PolicyEngine
    agent_registry: AgentRegistry
    agent_factory: AgentFactory
    models: ModelGateway
    tool_registry: ToolRegistry
    tool_platform: ToolPlatformService
    execution: ExecutionManager
    tool_broker: ToolBroker
    runtime: RuntimeAdapter
    skill_platform: SkillPlatform
    control: ControlService
    schedules: ScheduleService
    scheduler: ScheduleRunner
