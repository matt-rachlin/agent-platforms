"""Tests for span nesting, tree construction, and AgentEvent backwards compat."""

from datetime import UTC, datetime

import pytest

from claw.observe import AgentEvent, Observer, SpanNode


# ---------------------------------------------------------------------------
# Backwards compatibility
# ---------------------------------------------------------------------------


def test_agent_event_minimal_creation():
    """AgentEvent still works without any span fields."""
    event = AgentEvent("tool.called", "ada", "conv-123", {"tool": "shell"})
    assert event.event_type == "tool.called"
    assert event.agent_id == "ada"
    assert event.conversation_id == "conv-123"
    assert event.span_id  # auto-generated UUID
    assert event.parent_span_id is None
    assert event.run_id is None
    assert event.tokens is None
    assert event.cost_usd is None


def test_agent_event_to_dict_backwards_compat():
    """to_dict() includes span_id but omits None span fields."""
    event = AgentEvent("tool.called", "ada", "conv-123", {"tool": "shell"})
    d = event.to_dict()
    assert d["event_type"] == "tool.called"
    assert d["agent_id"] == "ada"
    assert d["data"]["tool"] == "shell"
    assert "timestamp" in d
    assert "span_id" in d
    assert "parent_span_id" not in d
    assert "run_id" not in d
    assert "tokens" not in d
    assert "cost_usd" not in d


def test_agent_event_with_all_span_fields():
    event = AgentEvent(
        "llm.requested",
        "ada",
        "conv-123",
        span_id="fixed-span-id",
        parent_span_id="parent-id",
        run_id="run-123",
        tokens={"input": 100, "output": 50},
        cost_usd=0.001,
    )
    d = event.to_dict()
    assert d["span_id"] == "fixed-span-id"
    assert d["parent_span_id"] == "parent-id"
    assert d["run_id"] == "run-123"
    assert d["tokens"] == {"input": 100, "output": 50}
    assert d["cost_usd"] == 0.001


# ---------------------------------------------------------------------------
# SpanNode
# ---------------------------------------------------------------------------


def test_span_node_to_dict_no_children():
    now = datetime.now(UTC)
    span = SpanNode(
        span_id="s1",
        parent_span_id=None,
        event_type="agent.started",
        agent_id="ada",
        started_at=now,
    )
    d = span.to_dict()
    assert d["span_id"] == "s1"
    assert d["parent_span_id"] is None
    assert d["event_type"] == "agent.started"
    assert d["agent_id"] == "ada"
    assert "started_at" in d
    assert d["children"] == []
    assert "ended_at" not in d
    assert "tokens" not in d
    assert "cost_usd" not in d


def test_span_node_to_dict_with_end():
    now = datetime.now(UTC)
    span = SpanNode(
        span_id="s1",
        parent_span_id=None,
        event_type="agent.started",
        agent_id="ada",
        started_at=now,
        ended_at=now,
        duration_ms=42,
        tokens={"input": 10},
        cost_usd=0.005,
    )
    d = span.to_dict()
    assert d["ended_at"] is not None
    assert d["duration_ms"] == 42
    assert d["tokens"] == {"input": 10}
    assert d["cost_usd"] == 0.005


def test_span_node_recursive_to_dict():
    now = datetime.now(UTC)
    root = SpanNode(span_id="root", parent_span_id=None, event_type="agent.started",
                    agent_id="ada", started_at=now)
    child1 = SpanNode(span_id="c1", parent_span_id="root", event_type="llm.requested",
                      agent_id="ada", started_at=now)
    child2 = SpanNode(span_id="c2", parent_span_id="root", event_type="tool.called",
                      agent_id="ada", started_at=now)
    grandchild = SpanNode(span_id="gc1", parent_span_id="c2", event_type="delegate.started",
                          agent_id="zur", started_at=now)
    root.children.extend([child1, child2])
    child2.children.append(grandchild)

    d = root.to_dict()
    assert len(d["children"]) == 2
    c2_dict = next(c for c in d["children"] if c["span_id"] == "c2")
    assert len(c2_dict["children"]) == 1
    assert c2_dict["children"][0]["span_id"] == "gc1"
    assert c2_dict["children"][0]["agent_id"] == "zur"


# ---------------------------------------------------------------------------
# Observer.start_span / end_span / get_run_tree
# ---------------------------------------------------------------------------


def test_observer_start_span_registers_root():
    obs = Observer()
    run_id = obs.start_run("ada", "conv-123")

    root_event = AgentEvent("agent.started", "ada", "conv-123", span_id="root")
    obs.start_span(run_id, root_event)

    tree = obs.get_run_tree(run_id)
    assert tree is not None
    assert tree.span_id == "root"
    assert tree.event_type == "agent.started"
    assert tree.children == []


def test_observer_span_nesting():
    obs = Observer()
    run_id = obs.start_run("ada", "conv-123")

    obs.start_span(run_id, AgentEvent("agent.started", "ada", "conv-123", span_id="root"))
    obs.start_span(run_id, AgentEvent("llm.requested", "ada", "conv-123",
                                      span_id="llm-1", parent_span_id="root"))
    obs.start_span(run_id, AgentEvent("tool.called", "ada", "conv-123",
                                      span_id="tool-1", parent_span_id="root"))

    tree = obs.get_run_tree(run_id)
    assert tree is not None
    assert tree.span_id == "root"
    assert len(tree.children) == 2
    child_ids = {c.span_id for c in tree.children}
    assert child_ids == {"llm-1", "tool-1"}


def test_observer_end_span_sets_duration():
    obs = Observer()
    run_id = obs.start_run("ada", "conv-123")

    obs.start_span(run_id, AgentEvent("agent.started", "ada", "conv-123", span_id="root"))
    obs.end_span("root")

    tree = obs.get_run_tree(run_id)
    assert tree.ended_at is not None
    assert tree.duration_ms is not None
    assert tree.duration_ms >= 0


def test_observer_end_span_with_tokens_and_cost():
    obs = Observer()
    run_id = obs.start_run("ada", "conv-123")

    obs.start_span(run_id, AgentEvent("llm.requested", "ada", "conv-123", span_id="llm"))
    obs.end_span("llm", tokens={"input": 200, "output": 75}, cost_usd=0.02)

    span = obs._spans["llm"]
    assert span.tokens == {"input": 200, "output": 75}
    assert span.cost_usd == 0.02


def test_observer_end_span_unknown_id_is_noop():
    obs = Observer()
    obs.end_span("nonexistent-span")  # should not raise


def test_observer_get_run_tree_no_spans():
    obs = Observer()
    run_id = obs.start_run("ada", "conv-123")
    assert obs.get_run_tree(run_id) is None


def test_observer_get_run_tree_unknown_run():
    obs = Observer()
    assert obs.get_run_tree("does-not-exist") is None


def test_observer_deep_nesting():
    obs = Observer()
    run_id = obs.start_run("ada", "conv-123")

    obs.start_span(run_id, AgentEvent("agent.started", "ada", "conv-123", span_id="root"))
    obs.start_span(run_id, AgentEvent("tool.called", "ada", "conv-123",
                                      span_id="delegate", parent_span_id="root"))
    obs.start_span(run_id, AgentEvent("agent.started", "zur", "conv-456",
                                      span_id="sub-root", parent_span_id="delegate"))
    obs.start_span(run_id, AgentEvent("llm.requested", "zur", "conv-456",
                                      span_id="sub-llm", parent_span_id="sub-root"))

    tree = obs.get_run_tree(run_id)
    assert tree.span_id == "root"
    assert len(tree.children) == 1
    delegate_node = tree.children[0]
    assert delegate_node.span_id == "delegate"
    assert len(delegate_node.children) == 1
    sub_root = delegate_node.children[0]
    assert sub_root.span_id == "sub-root"
    assert len(sub_root.children) == 1
    assert sub_root.children[0].span_id == "sub-llm"


# ---------------------------------------------------------------------------
# Observer.end_run (async)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_observer_end_run_is_async():
    obs = Observer()
    run_id = obs.start_run("ada", "conv-123")
    await obs.end_run(run_id)

    activity = obs.get_activity()
    assert len(activity["active"]) == 0
    assert len(activity["recent"]) == 1
    assert activity["recent"][0]["agent_id"] == "ada"


@pytest.mark.asyncio
async def test_observer_end_run_unknown_id_is_noop():
    obs = Observer()
    await obs.end_run("nonexistent")  # should not raise


# ---------------------------------------------------------------------------
# Full round-trip: start_run → spans → end_run → tree serialization
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_span_tree_full_round_trip():
    obs = Observer()
    run_id = obs.start_run("ada", "conv-abc")

    root_event = AgentEvent("agent.started", "ada", "conv-abc", span_id="root")
    obs.start_span(run_id, root_event)

    llm_event = AgentEvent("llm.requested", "ada", "conv-abc",
                            span_id="llm", parent_span_id="root")
    obs.start_span(run_id, llm_event)
    obs.end_span("llm", tokens={"input": 50, "output": 30})

    obs.end_span("root")
    await obs.end_run(run_id)

    # run is moved to recent
    activity = obs.get_activity()
    assert len(activity["recent"]) == 1

    # tree is still accessible via _spans
    root_span = obs._spans.get("root")
    assert root_span is not None
    d = root_span.to_dict()
    assert d["span_id"] == "root"
    assert len(d["children"]) == 1
    assert d["children"][0]["span_id"] == "llm"
    assert d["children"][0]["tokens"] == {"input": 50, "output": 30}
    assert d["children"][0]["duration_ms"] is not None
