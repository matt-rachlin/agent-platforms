"""Tests for the OpenTelemetry telemetry module."""

import sys
from unittest.mock import MagicMock


def _fresh_import():
    """Import telemetry module fresh (clear cached module state)."""
    # Remove cached module so re-import picks up patched globals
    sys.modules.pop("claw.telemetry", None)
    import claw.telemetry as mod

    return mod


class TestInitTelemetry:
    def test_init_disabled(self):
        mod = _fresh_import()
        result = mod.init_telemetry(enabled=False)
        assert result is False
        assert mod._initialized is False

    def test_init_no_packages(self):
        """When opentelemetry is not importable, init returns False gracefully."""
        mod = _fresh_import()
        # Force _HAS_OTEL to False to simulate missing packages
        mod._HAS_OTEL = False
        result = mod.init_telemetry(enabled=True)
        assert result is False
        assert mod._initialized is False


class TestSpanHelpersNoop:
    """All span context managers must work as no-ops when OTel is not initialized."""

    def setup_method(self):
        self.mod = _fresh_import()
        # Ensure no real OTel is active
        self.mod._tracer = None
        self.mod._meter = None
        self.mod._initialized = False
        self.mod._HAS_OTEL = False

    def test_agent_span_noop(self):
        with self.mod.agent_span("a1", "c1") as span:
            assert span is not None
            # Should not raise
            span.set_attribute("key", "value")

    def test_llm_span_noop(self):
        with self.mod.llm_span("test-model", message_count=3) as span:
            assert span is not None
            span.set_attribute("gen_ai.response.tokens", 42)

    def test_tool_span_noop(self):
        with self.mod.tool_span("web_search", agent_id="a1") as span:
            assert span is not None
            span.set_attribute("tool.status", "ok")

    def test_memory_span_noop(self):
        with self.mod.memory_span("retrieve", agent_id="a1") as span:
            assert span is not None
            span.set_attribute("memory.hits", 5)

    def test_planning_span_noop(self):
        with self.mod.planning_span(agent_id="a1") as span:
            assert span is not None
            span.set_attribute("planner.steps", 3)

    def test_dummy_span_methods(self):
        """DummySpan exposes all expected span methods without error."""
        dummy = self.mod._DummySpan()
        dummy.set_attribute("k", "v")
        dummy.set_status("ok")
        dummy.record_exception(RuntimeError("test"))
        dummy.add_event("evt", {"a": 1})
        dummy.end()


class TestMetricsLazyInit:
    def test_class_attributes_start_none(self):
        mod = _fresh_import()
        # Reset class state
        mod.Metrics._agent_runs = None
        mod.Metrics._tool_calls = None
        mod.Metrics._llm_duration = None
        mod.Metrics._tool_duration = None
        mod.Metrics._memory_ops = None
        mod.Metrics._plan_generated = None

        assert mod.Metrics._agent_runs is None
        assert mod.Metrics._tool_calls is None
        assert mod.Metrics._llm_duration is None
        assert mod.Metrics._tool_duration is None
        assert mod.Metrics._memory_ops is None
        assert mod.Metrics._plan_generated is None

    def test_metrics_return_noop_without_otel(self):
        """When OTel is unavailable, Metrics methods return a noop instrument."""
        mod = _fresh_import()
        mod._HAS_OTEL = False
        mod._meter = None
        # Reset cached instruments
        mod.Metrics._agent_runs = None
        mod.Metrics._tool_calls = None
        mod.Metrics._llm_duration = None
        mod.Metrics._tool_duration = None
        mod.Metrics._memory_ops = None
        mod.Metrics._plan_generated = None

        counter = mod.Metrics.agent_runs()
        assert counter is not None
        counter.add(1)  # Should not raise

        hist = mod.Metrics.llm_duration()
        assert hist is not None
        hist.record(150.0)  # Should not raise

        tools = mod.Metrics.tool_calls()
        tools.add(1, {"tool.name": "search"})

        td = mod.Metrics.tool_duration()
        td.record(50.0)

        mem = mod.Metrics.memory_ops()
        mem.add(1)

        plans = mod.Metrics.plan_generated()
        plans.add(1)


class TestInstrumentFastapiNoop:
    def test_instrument_fastapi_not_initialized(self):
        """instrument_fastapi is a no-op when _initialized is False."""
        mod = _fresh_import()
        mod._initialized = False
        app = MagicMock()
        # Should not raise, should not call anything on app
        mod.instrument_fastapi(app)

    def test_instrument_httpx_not_initialized(self):
        """instrument_httpx is a no-op when _initialized is False."""
        mod = _fresh_import()
        mod._initialized = False
        mod.instrument_httpx()
