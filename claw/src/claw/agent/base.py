from dataclasses import dataclass, field


@dataclass
class AgentDefinition:
    id: str
    name: str
    model: str
    system_prompt: str
    parent_id: str | None = None
    allowed_tools: list[str] = field(default_factory=list)
    metadata: dict = field(default_factory=dict)
