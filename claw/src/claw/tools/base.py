from abc import ABC, abstractmethod

from pydantic import BaseModel

from claw.llm.types import ToolSpec


class ToolResult(BaseModel):
    success: bool
    output: str
    error: str | None = None


class Tool(ABC):
    @property
    @abstractmethod
    def name(self) -> str: ...

    @property
    @abstractmethod
    def description(self) -> str: ...

    @property
    @abstractmethod
    def parameters_schema(self) -> dict: ...

    @property
    def requires_approval(self) -> bool:
        return False

    @abstractmethod
    async def execute(self, params: dict) -> ToolResult: ...

    def to_spec(self) -> ToolSpec:
        return ToolSpec(
            function={
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters_schema,
            }
        )
