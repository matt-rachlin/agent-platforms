"""NATS JetStream relay for the transactional outbox.

The relay is one *consumer* of the outbox, not its owner. It claims the delivery
rows registered to ``nats_relay`` and marks only those, so the read-model
projector — which claims ``read_models`` rows — sees every event too. Before that
split both used the single shared ``event_outbox.state`` column and whichever
process claimed a row first consumed it for good.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from punty.store.base import OUTBOX_CONSUMER_NATS_RELAY, SqlStore
from punty.store.projector import default_owner


class NatsOutboxRelay:
    """Publish the canonical transactional outbox to NATS JetStream."""

    def __init__(
        self,
        store: SqlStore,
        url: str | None,
        poll_seconds: float = 0.25,
        consumer: str = OUTBOX_CONSUMER_NATS_RELAY,
        jetstream: Any = None,
    ) -> None:
        self.store = store
        self.url = url
        self.poll_seconds = poll_seconds
        self.consumer = consumer
        self.owner = default_owner("nats-relay")
        self._client: Any = None
        #: Injectable so the relay loop can be driven against a stand-in broker.
        self._jetstream: Any = jetstream
        self._task: asyncio.Task[None] | None = None
        self._last_error: str | None = None

    @property
    def configured(self) -> bool:
        return bool(self.url)

    async def start(self) -> None:
        if self._task is not None:
            return
        if self._jetstream is None:
            if not self.url:
                return
            import nats

            self._client = await nats.connect(
                self.url, connect_timeout=3, max_reconnect_attempts=3, reconnect_time_wait=0.5
            )
            self._jetstream = self._client.jetstream()
            try:
                await self._jetstream.add_stream(name="PUNTY_EVENTS", subjects=["harness.events.>"])
            except Exception as error:  # stream exists, or the server is briefly busy
                if "stream name already in use" not in str(error).lower():
                    self._last_error = str(error)
        # Registering from sequence 0 relays the whole outbox on a database that has
        # never had a relay. A database that ran the legacy shared-claim relay is
        # adopted at its published watermark by ``bootstrap_outbox_consumers``
        # before this point, so an upgrade does not re-publish the journal.
        await asyncio.to_thread(self.store.register_outbox_consumer, self.consumer, 0)
        self._task = asyncio.create_task(self._run(), name="nats-outbox-relay")

    async def _run(self) -> None:
        while True:
            try:
                records = await asyncio.to_thread(
                    self.store.claim_consumer_batch, self.consumer, 100, self.owner
                )
                for record in records:
                    try:
                        payload = json.dumps(record.envelope, separators=(",", ":")).encode()
                        await self._jetstream.publish(
                            record.topic, payload, headers={"Nats-Msg-Id": record.event_id}
                        )
                        await asyncio.to_thread(
                            self.store.mark_consumer_delivered, self.consumer, [record.id]
                        )
                    except Exception as error:  # keep the row pending for retry
                        self._last_error = str(error)
                        await asyncio.to_thread(
                            self.store.mark_consumer_failed,
                            self.consumer,
                            record.id,
                            self._last_error,
                        )
                await asyncio.sleep(self.poll_seconds if not records else 0)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self._last_error = str(error)
                await asyncio.sleep(1)

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
            await asyncio.to_thread(self.store.release_consumer_lease, self.consumer, self.owner)
        if self._client is not None:
            await self._client.drain()
            self._client = None

    async def health(self) -> dict[str, Any]:
        connected = bool(self._client is not None and self._client.is_connected)
        return {
            "configured": self.configured,
            "connected": connected,
            # This relay's own backlog, not the outbox aggregate: another consumer
            # being behind is not this relay's problem to report.
            "pending": self.store.count_consumer_pending(self.consumer),
            "last_error": self._last_error,
        }
