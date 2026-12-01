from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - typing only, keeps langgraph optional
    from langchain_core.runnables import RunnableConfig
    from langgraph.checkpoint.base import (
        ChannelVersions,
        Checkpoint,
        CheckpointMetadata,
        CheckpointTuple,
    )

from punty.store.base import SqlStore
from punty.store.executor import offload


def thread_id_for(run_id: str, namespace: str | None = None) -> str:
    """Map a harness run ID onto a LangGraph thread ID.

    The mapping is deterministic so that a fresh process can rebuild the thread
    reference from durable harness state alone, with no in-memory bookkeeping.
    Per-agent threads are explicitly namespaced, per specification 04 section 8.
    """
    return run_id if namespace is None else f"{run_id}::{namespace}"


def thread_config(run_id: str, namespace: str | None = None) -> dict[str, Any]:
    return {"configurable": {"thread_id": thread_id_for(run_id, namespace)}}


def _async_saver_class() -> Any:
    """Build the async-capable saver class lazily, so langgraph stays optional."""

    from punty.store.checkpoints import PuntyCheckpointSaver

    class AsyncPuntyCheckpointSaver(PuntyCheckpointSaver):
        """Async surface over the authority-store saver.

        ``PuntyCheckpointSaver`` implements the synchronous half of
        ``BaseCheckpointSaver``, whose async half raises ``NotImplementedError`` by
        default; LangGraph's ``astream``/``ainvoke`` path uses only the async half.
        The store's connection handling is synchronous, so each coroutine offloads
        to the store executor rather than running the write on the event loop. The
        original reasoning here — that the writes are "small and transactional" —
        does not hold: a small write is still a database round trip, and under
        PostgreSQL over a socket that is milliseconds of loop time per checkpoint,
        paid by every other request and every concurrent run.

        Reads and writes alike offload *unless* the caller already holds a
        transaction on this thread. ``SqlStore`` keeps its transaction in a
        ``threading.local``, so a checkpoint write moved to a worker while a caller
        held a transaction would open its own and silently leave the caller's
        atomicity behind.
        """

        async def aget_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
            if self.store.in_transaction:
                return self.get_tuple(config)
            return await offload(self.get_tuple, config)

        async def alist(
            self,
            config: RunnableConfig | None,
            *,
            filter: dict[str, Any] | None = None,  # noqa: A002 - name fixed by base class
            before: RunnableConfig | None = None,
            limit: int | None = None,
        ) -> AsyncIterator[CheckpointTuple]:
            for item in self.list(config, filter=filter, before=before, limit=limit):
                yield item

        async def aput(
            self,
            config: RunnableConfig,
            checkpoint: Checkpoint,
            metadata: CheckpointMetadata,
            new_versions: ChannelVersions,
        ) -> RunnableConfig:
            if self.store.in_transaction:
                return self.put(config, checkpoint, metadata, new_versions)
            return await offload(self.put, config, checkpoint, metadata, new_versions)

        async def aput_writes(
            self,
            config: RunnableConfig,
            writes: Sequence[tuple[str, Any]],
            task_id: str,
            task_path: str = "",
        ) -> None:
            if self.store.in_transaction:
                self.put_writes(config, writes, task_id, task_path)
            else:
                await offload(self.put_writes, config, writes, task_id, task_path)

        async def adelete_thread(self, thread_id: str) -> None:
            self.delete_thread(thread_id)

    return AsyncPuntyCheckpointSaver


class CheckpointBackend:
    """Durable LangGraph checkpoint storage over the harness authority store.

    Graph state is run state, so it lives in the same authoritative database as
    lifecycle and events (tables ``graph_checkpoints``/``graph_checkpoint_writes``,
    migration ``0002``). Under the PostgreSQL adapter that makes checkpoints part of
    the same authority store the specification calls authoritative; under SQLite it
    keeps the offline demo path identical. The previous standalone SQLite file could
    diverge from the authority store on restore and had no PostgreSQL story at all.
    """

    def __init__(self, store: SqlStore) -> None:
        self.store = store
        self._saver: Any = None

    @staticmethod
    def available() -> bool:
        try:
            from langgraph.checkpoint.base import BaseCheckpointSaver  # noqa: F401

            return True
        except ImportError:
            return False

    @property
    def opened(self) -> bool:
        return self._saver is not None

    async def saver(self) -> Any:
        if self._saver is None:
            self._saver = _async_saver_class()(self.store)
        return self._saver

    async def close(self) -> None:
        # The store owns its connection lifecycle; the saver holds nothing else.
        self._saver = None

    async def has_thread(self, run_id: str, namespace: str | None = None) -> bool:
        saver = await self.saver()
        return await saver.aget_tuple(thread_config(run_id, namespace)) is not None

    async def latest_checkpoint_id(self, run_id: str, namespace: str | None = None) -> str | None:
        saver = await self.saver()
        tuple_ = await saver.aget_tuple(thread_config(run_id, namespace))
        if tuple_ is None:
            return None
        configurable = tuple_.config.get("configurable", {})
        checkpoint_id = configurable.get("checkpoint_id")
        return None if checkpoint_id is None else str(checkpoint_id)
