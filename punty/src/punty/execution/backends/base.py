from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Protocol

from punty.execution.models import ExecutionEnvelope, ExecutionResult


class ExecutionBackend(ABC):
    name: str

    @abstractmethod
    async def execute(self, envelope: ExecutionEnvelope) -> ExecutionResult:
        raise NotImplementedError

    @abstractmethod
    async def health(self) -> dict[str, object]:
        raise NotImplementedError


class ProcessLifecycle(Protocol):
    """Callbacks made by the backend at actual operating-system process boundaries."""

    async def after_spawn(self) -> None: ...

    async def on_exit(self, *, return_code: int | None) -> None: ...


class _NoopProcessLifecycle:
    async def after_spawn(self) -> None:
        return None

    async def on_exit(self, *, return_code: int | None) -> None:
        del return_code


class OneShotProcessBackend(ExecutionBackend, ABC):
    """Backend whose one execution owns one OS child until that child exits.

    Service adapters such as ``native`` and ``connector`` deliberately do not
    implement this contract.  Direct backend callers retain ``execute()`` while
    ExecutionManager can provide the real lifecycle observer through
    ``execute_one_shot()``.
    """

    async def execute(self, envelope: ExecutionEnvelope) -> ExecutionResult:
        return await self.execute_one_shot(envelope, _NoopProcessLifecycle())

    @abstractmethod
    async def execute_one_shot(
        self,
        envelope: ExecutionEnvelope,
        lifecycle: ProcessLifecycle,
    ) -> ExecutionResult:
        raise NotImplementedError
