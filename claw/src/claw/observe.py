from __future__ import annotations

import json
import logging
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import redis.asyncio as aioredis

if TYPE_CHECKING:
    import asyncpg

logger = logging.getLogger("claw.observe")

ACTIVITY_CHANNEL = "claw:activity"


@dataclass
class AgentEvent:
    event_type: str
    agent_id: str
    conversation_id: str
    data: dict = field(default_factory=dict)
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))
    # Span context — all have defaults for backwards compatibility
    span_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    parent_span_id: str | None = None
    run_id: str | None = None
    tokens: dict | None = None
    cost_usd: float | None = None

    def to_dict(self) -> dict:
        d = {
            "event_type": self.event_type,
            "agent_id": self.agent_id,
            "conversation_id": self.conversation_id,
            "data": self.data,
            "timestamp": self.timestamp.isoformat(),
            "span_id": self.span_id,
        }
        if self.parent_span_id is not None:
            d["parent_span_id"] = self.parent_span_id
        if self.run_id is not None:
            d["run_id"] = self.run_id
        if self.tokens is not None:
            d["tokens"] = self.tokens
        if self.cost_usd is not None:
            d["cost_usd"] = self.cost_usd
        return d


@dataclass
class SpanNode:
    span_id: str
    parent_span_id: str | None
    event_type: str
    agent_id: str
    started_at: datetime
    ended_at: datetime | None = None
    duration_ms: int | None = None
    tokens: dict | None = None
    cost_usd: float | None = None
    data: dict = field(default_factory=dict)
    children: list[SpanNode] = field(default_factory=list)

    def to_dict(self) -> dict:
        d = {
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "event_type": self.event_type,
            "agent_id": self.agent_id,
            "started_at": self.started_at.isoformat(),
            "data": self.data,
            "children": [c.to_dict() for c in self.children],
        }
        if self.ended_at:
            d["ended_at"] = self.ended_at.isoformat()
            d["duration_ms"] = self.duration_ms
        if self.tokens is not None:
            d["tokens"] = self.tokens
        if self.cost_usd is not None:
            d["cost_usd"] = self.cost_usd
        return d


@dataclass
class AgentRun:
    run_id: str
    agent_id: str
    conversation_id: str
    started_at: datetime
    completed_at: datetime | None = None
    duration_ms: int | None = None
    events: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        d = {
            "run_id": self.run_id,
            "agent_id": self.agent_id,
            "conversation_id": self.conversation_id,
            "started_at": self.started_at.isoformat(),
            "events": self.events,
        }
        if self.completed_at:
            d["completed_at"] = self.completed_at.isoformat()
            d["duration_ms"] = self.duration_ms
        return d


class Observer:
    def __init__(self, redis_client: aioredis.Redis | None = None):
        self._redis = redis_client
        self._active: dict[str, AgentRun] = {}
        self._recent: deque[AgentRun] = deque(maxlen=50)
        self._spans: dict[str, SpanNode] = {}
        self._run_spans: dict[str, list[str]] = {}

    def start_run(self, agent_id: str, conversation_id: str) -> str:
        run_id = str(uuid.uuid4())
        run = AgentRun(
            run_id=run_id,
            agent_id=agent_id,
            conversation_id=conversation_id,
            started_at=datetime.now(UTC),
        )
        self._active[run_id] = run
        return run_id

    async def end_run(self, run_id: str, *, pool: asyncpg.Pool | None = None) -> None:
        run = self._active.pop(run_id, None)
        if run:
            run.completed_at = datetime.now(UTC)
            run.duration_ms = int((run.completed_at - run.started_at).total_seconds() * 1000)
            self._recent.appendleft(run)

            if pool:
                from claw.db.traces import insert_trace

                tree = self.get_run_tree(run_id)
                if tree:
                    try:
                        await insert_trace(pool, run_id, run.conversation_id, tree)
                    except Exception:
                        logger.debug("Failed to persist trace for run %s", run_id, exc_info=True)

    def start_span(self, run_id: str, event: AgentEvent) -> str:
        span = SpanNode(
            span_id=event.span_id,
            parent_span_id=event.parent_span_id,
            event_type=event.event_type,
            agent_id=event.agent_id,
            started_at=event.timestamp,
            tokens=event.tokens,
            cost_usd=event.cost_usd,
            data=event.data,
        )
        self._spans[event.span_id] = span
        self._run_spans.setdefault(run_id, []).append(event.span_id)

        # Attach to parent span if it exists (cross-run attachment is intentional
        # so delegation hierarchies are visible in the parent run's tree)
        if event.parent_span_id:
            parent = self._spans.get(event.parent_span_id)
            if parent:
                parent.children.append(span)

        return event.span_id

    def end_span(
        self,
        span_id: str,
        tokens: dict | None = None,
        cost_usd: float | None = None,
    ) -> None:
        span = self._spans.get(span_id)
        if span:
            span.ended_at = datetime.now(UTC)
            span.duration_ms = int((span.ended_at - span.started_at).total_seconds() * 1000)
            if tokens is not None:
                span.tokens = tokens
            if cost_usd is not None:
                span.cost_usd = cost_usd

    def get_run_tree(self, run_id: str) -> SpanNode | None:
        """Return the root SpanNode for a run (the span with no parent within this run)."""
        span_ids = self._run_spans.get(run_id, [])
        if not span_ids:
            return None
        run_span_set = set(span_ids)
        for sid in span_ids:
            span = self._spans.get(sid)
            if span and (span.parent_span_id is None or span.parent_span_id not in run_span_set):
                return span
        return None

    async def emit(self, event: AgentEvent, *, run_id: str | None = None) -> None:
        event_dict = event.to_dict()

        # Structured log
        logger.info(
            "%s agent=%s conv=%s %s",
            event.event_type,
            event.agent_id,
            event.conversation_id[:8] if event.conversation_id else "?",
            json.dumps(event.data) if event.data else "",
        )

        # Track in active run
        if run_id and run_id in self._active:
            self._active[run_id].events.append(event_dict)

        # Publish to Redis for SSE subscribers
        if self._redis:
            try:
                await self._redis.publish(ACTIVITY_CHANNEL, json.dumps(event_dict))
            except Exception:
                logger.debug("Failed to publish event to Redis")

    def get_activity(self) -> dict:
        return {
            "active": [r.to_dict() for r in self._active.values()],
            "recent": [r.to_dict() for r in self._recent],
        }

    async def subscribe_events(self):
        if not self._redis:
            return
        pubsub = self._redis.pubsub()
        await pubsub.subscribe(ACTIVITY_CHANNEL)
        try:
            async for message in pubsub.listen():
                if message["type"] != "message":
                    continue
                yield json.loads(message["data"])
        finally:
            await pubsub.unsubscribe(ACTIVITY_CHANNEL)
            await pubsub.aclose()
