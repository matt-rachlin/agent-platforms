"""Durable LangGraph checkpointer backed by the harness authority store.

Importing this module requires the ``agents`` optional dependency. The
checkpoint blobs are opaque to the control plane: they are serializer-tagged
by LangGraph's own serde and stored base64-encoded, so the same rows are
readable under SQLite and PostgreSQL.

Durability is the point. A graph interrupted for approval writes a checkpoint
inside the harness transaction boundary; after a full process restart a new
saver over the same database resumes the same thread.
"""

from __future__ import annotations

import base64
from collections.abc import Iterator, Sequence
from typing import Any, cast

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    BaseCheckpointSaver,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    get_checkpoint_id,
)
from langgraph.checkpoint.serde.base import SerializerProtocol

from punty.store.base import CheckpointRecord, CheckpointWriteRecord, SqlStore
from punty.time import iso_now


class PuntyCheckpointSaver(BaseCheckpointSaver[str]):
    """LangGraph ``BaseCheckpointSaver`` over :class:`SqlStore`.

    Works against either adapter. Under PostgreSQL the writes are transactional
    and survive process restarts; under SQLite it keeps the offline demo path
    identical.
    """

    def __init__(
        self,
        store: SqlStore,
        *,
        serde: SerializerProtocol | None = None,
        run_id: str | None = None,
        workspace_id: str | None = None,
    ) -> None:
        super().__init__(serde=serde)
        self.store = store
        self.run_id = run_id
        self.workspace_id = workspace_id

    # Encoding helpers ---------------------------------------------------------------
    def _dump(self, value: Any) -> tuple[str, str]:
        type_name, payload = self.serde.dumps_typed(value)
        return type_name, base64.b64encode(payload).decode("ascii")

    def _load(self, type_name: str, encoded: str) -> Any:
        return self.serde.loads_typed((type_name, base64.b64decode(encoded.encode("ascii"))))

    def _dump_metadata(self, metadata: CheckpointMetadata) -> dict[str, Any]:
        """Store metadata through the same serde as the checkpoint.

        ``SerializerProtocol`` only exposes ``dumps_typed``/``loads_typed``, so
        the serializer tag travels with the payload. A plain-JSON copy of the
        scalar keys is kept alongside it purely so operators can inspect
        ``source``/``step`` in SQL without decoding.
        """
        serializer, blob = self._dump(dict(metadata))
        readable = {
            key: value
            for key, value in dict(metadata).items()
            if isinstance(value, str | int | float | bool | type(None))
        }
        return {"serializer": serializer, "data": blob, "readable": readable}

    def _load_metadata(self, raw: dict[str, Any]) -> CheckpointMetadata:
        serializer = raw.get("serializer")
        blob = raw.get("data")
        if not isinstance(serializer, str) or not isinstance(blob, str):
            return CheckpointMetadata()
        loaded = self._load(serializer, blob)
        return (
            cast(CheckpointMetadata, loaded) if isinstance(loaded, dict) else CheckpointMetadata()
        )

    @staticmethod
    def _keys(config: RunnableConfig) -> tuple[str, str]:
        configurable: dict[str, Any] = dict(config.get("configurable", {}))
        thread_id = str(configurable["thread_id"])
        checkpoint_ns = str(configurable.get("checkpoint_ns", "") or "")
        return thread_id, checkpoint_ns

    # BaseCheckpointSaver ---------------------------------------------------------------
    def put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        thread_id, checkpoint_ns = self._keys(config)
        parent_checkpoint_id = get_checkpoint_id(config) or None
        serializer, blob = self._dump(checkpoint)
        self.store.put_checkpoint(
            CheckpointRecord(
                thread_id=thread_id,
                checkpoint_ns=checkpoint_ns,
                checkpoint_id=str(checkpoint["id"]),
                parent_checkpoint_id=parent_checkpoint_id,
                run_id=self.run_id,
                workspace_id=self.workspace_id,
                serializer=serializer,
                checkpoint=blob,
                metadata=self._dump_metadata(metadata),
                created_at=str(checkpoint.get("ts") or iso_now()),
            )
        )
        return cast(
            RunnableConfig,
            {
                "configurable": {
                    "thread_id": thread_id,
                    "checkpoint_ns": checkpoint_ns,
                    "checkpoint_id": checkpoint["id"],
                }
            },
        )

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        thread_id, checkpoint_ns = self._keys(config)
        checkpoint_id = get_checkpoint_id(config)
        if not checkpoint_id:
            raise ValueError("put_writes requires a checkpoint_id in the config")
        records = []
        for index, (channel, value) in enumerate(writes):
            serializer, blob = self._dump(value)
            records.append(
                CheckpointWriteRecord(
                    thread_id=thread_id,
                    checkpoint_ns=checkpoint_ns,
                    checkpoint_id=str(checkpoint_id),
                    task_id=task_id,
                    task_path=task_path,
                    idx=index,
                    channel=channel,
                    serializer=serializer,
                    value=blob,
                )
            )
        self.store.put_checkpoint_writes(records)

    def get_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        thread_id, checkpoint_ns = self._keys(config)
        checkpoint_id = get_checkpoint_id(config)
        record = self.store.get_checkpoint(thread_id, checkpoint_ns, checkpoint_id or None)
        return None if record is None else self._tuple(record)

    def list(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,  # noqa: A002 - name fixed by the base class
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> Iterator[CheckpointTuple]:
        if config is None:
            return
        thread_id, checkpoint_ns = self._keys(config)
        before_id = get_checkpoint_id(before) if before else None
        records = self.store.list_checkpoints(
            thread_id, checkpoint_ns, before_checkpoint_id=before_id, limit=limit or 100
        )
        yielded = 0
        for record in records:
            candidate = self._tuple(record)
            if filter and not _matches(candidate.metadata, filter):
                continue
            yield candidate
            yielded += 1
            if limit is not None and yielded >= limit:
                return

    def delete_thread(self, thread_id: str) -> None:
        self.store.delete_checkpoint_thread(thread_id)

    # Internals ----------------------------------------------------------------------
    def _tuple(self, record: CheckpointRecord) -> CheckpointTuple:
        config = cast(
            RunnableConfig,
            {
                "configurable": {
                    "thread_id": record.thread_id,
                    "checkpoint_ns": record.checkpoint_ns,
                    "checkpoint_id": record.checkpoint_id,
                }
            },
        )
        parent_config: RunnableConfig | None = None
        if record.parent_checkpoint_id:
            parent_config = cast(
                RunnableConfig,
                {
                    "configurable": {
                        "thread_id": record.thread_id,
                        "checkpoint_ns": record.checkpoint_ns,
                        "checkpoint_id": record.parent_checkpoint_id,
                    }
                },
            )
        writes = self.store.list_checkpoint_writes(
            record.thread_id, record.checkpoint_ns, record.checkpoint_id
        )
        pending = [
            (write.task_id, write.channel, self._load(write.serializer, write.value))
            for write in writes
        ]
        return CheckpointTuple(
            config=config,
            checkpoint=self._load(record.serializer, record.checkpoint),
            metadata=self._load_metadata(record.metadata),
            parent_config=parent_config,
            pending_writes=pending,
        )


def _matches(metadata: CheckpointMetadata, filters: dict[str, Any]) -> bool:
    plain = cast(dict[str, Any], metadata)
    return all(plain.get(key) == value for key, value in filters.items())


__all__ = ["PuntyCheckpointSaver"]
