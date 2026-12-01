"""OpenTelemetry setup for Claw — tracing, metrics, and GenAI conventions."""

import logging
from contextlib import contextmanager
from typing import Any

logger = logging.getLogger(__name__)

# Lazy imports — OTel packages are optional
_tracer = None
_meter = None
_initialized = False

# Check once at import time whether opentelemetry is available
try:
    from opentelemetry import metrics as otel_metrics
    from opentelemetry import trace

    _HAS_OTEL = True
except ImportError:
    _HAS_OTEL = False


class _DummySpan:
    """Minimal stand-in when OpenTelemetry is not available."""

    def set_attribute(self, key: str, value: Any) -> None:
        pass

    def set_status(self, *args: Any, **kwargs: Any) -> None:
        pass

    def record_exception(self, exception: BaseException, **kwargs: Any) -> None:
        pass

    def add_event(self, name: str, attributes: dict | None = None) -> None:
        pass

    def end(self) -> None:
        pass


_DUMMY_SPAN = _DummySpan()


def init_telemetry(
    service_name: str = "claw",
    endpoint: str = "http://localhost:4317",
    enabled: bool = True,
) -> bool:
    """Initialize OpenTelemetry tracing and metrics. Returns True if successful."""
    global _tracer, _meter, _initialized

    if not enabled:
        logger.info("OpenTelemetry disabled")
        return False

    if not _HAS_OTEL:
        logger.info("OpenTelemetry packages not installed — telemetry disabled")
        return False

    try:
        from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
        from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        resource = Resource.create({
            "service.name": service_name,
            "service.version": "0.1.0",
        })

        # Tracing
        trace_provider = TracerProvider(resource=resource)
        trace_provider.add_span_processor(
            BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, insecure=True))
        )
        trace.set_tracer_provider(trace_provider)
        _tracer = trace.get_tracer("claw")

        # Metrics
        metric_reader = PeriodicExportingMetricReader(
            OTLPMetricExporter(endpoint=endpoint, insecure=True),
            export_interval_millis=30000,
        )
        meter_provider = MeterProvider(resource=resource, metric_readers=[metric_reader])
        otel_metrics.set_meter_provider(meter_provider)
        _meter = otel_metrics.get_meter("claw")

        _initialized = True
        logger.info("OpenTelemetry initialized (endpoint=%s)", endpoint)
        return True

    except ImportError:
        logger.info("OpenTelemetry SDK packages not installed — telemetry disabled")
        return False
    except Exception:
        logger.exception("Failed to initialize OpenTelemetry")
        return False


def get_tracer():
    """Get the Claw tracer (or a no-op proxy if OTel not initialized)."""
    if _tracer:
        return _tracer
    if _HAS_OTEL:
        return trace.get_tracer("claw")
    return None


def get_meter():
    """Get the Claw meter (or a no-op proxy if OTel not initialized)."""
    if _meter:
        return _meter
    if _HAS_OTEL:
        return otel_metrics.get_meter("claw")
    return None


# ── Span helpers ──────────────────────────────────────────────────────────


@contextmanager
def agent_span(agent_id: str, conversation_id: str, **attrs):
    """Create a span for an agent run with GenAI attributes."""
    tracer = get_tracer()
    if tracer is None:
        yield _DUMMY_SPAN
        return
    with tracer.start_as_current_span(
        "agent.run",
        attributes={
            "agent.id": agent_id,
            "agent.conversation_id": conversation_id,
            **attrs,
        },
    ) as span:
        yield span


@contextmanager
def llm_span(model: str, message_count: int = 0, **attrs):
    """Create a span for an LLM call with GenAI semantic conventions."""
    tracer = get_tracer()
    if tracer is None:
        yield _DUMMY_SPAN
        return
    with tracer.start_as_current_span(
        "gen_ai.chat",
        attributes={
            "gen_ai.system": "ollama",
            "gen_ai.request.model": model,
            "gen_ai.request.message_count": message_count,
            **attrs,
        },
    ) as span:
        yield span


@contextmanager
def tool_span(tool_name: str, agent_id: str = "", **attrs):
    """Create a span for a tool execution."""
    tracer = get_tracer()
    if tracer is None:
        yield _DUMMY_SPAN
        return
    with tracer.start_as_current_span(
        "tool.execute",
        attributes={
            "tool.name": tool_name,
            "agent.id": agent_id,
            **attrs,
        },
    ) as span:
        yield span


@contextmanager
def memory_span(operation: str, agent_id: str = "", **attrs):
    """Create a span for a memory operation."""
    tracer = get_tracer()
    if tracer is None:
        yield _DUMMY_SPAN
        return
    with tracer.start_as_current_span(
        f"memory.{operation}",
        attributes={
            "memory.operation": operation,
            "agent.id": agent_id,
            **attrs,
        },
    ) as span:
        yield span


@contextmanager
def planning_span(agent_id: str = "", **attrs):
    """Create a span for plan generation."""
    tracer = get_tracer()
    if tracer is None:
        yield _DUMMY_SPAN
        return
    with tracer.start_as_current_span(
        "planner.generate",
        attributes={
            "agent.id": agent_id,
            **attrs,
        },
    ) as span:
        yield span


# ── Metrics ───────────────────────────────────────────────────────────────


class _NoopInstrument:
    """Stand-in metric instrument when OTel is unavailable."""

    def add(self, amount: int | float = 1, attributes: dict | None = None) -> None:
        pass

    def record(self, amount: int | float = 0, attributes: dict | None = None) -> None:
        pass


_NOOP_INSTRUMENT = _NoopInstrument()


class Metrics:
    """Lazy-initialized metric instruments."""

    _agent_runs = None
    _tool_calls = None
    _llm_duration = None
    _tool_duration = None
    _memory_ops = None
    _plan_generated = None

    @classmethod
    def agent_runs(cls):
        if cls._agent_runs is None:
            meter = get_meter()
            if meter is None:
                return _NOOP_INSTRUMENT
            cls._agent_runs = meter.create_counter(
                "claw.agent.runs",
                description="Number of agent runs",
            )
        return cls._agent_runs

    @classmethod
    def tool_calls(cls):
        if cls._tool_calls is None:
            meter = get_meter()
            if meter is None:
                return _NOOP_INSTRUMENT
            cls._tool_calls = meter.create_counter(
                "claw.tool.calls",
                description="Number of tool calls",
            )
        return cls._tool_calls

    @classmethod
    def llm_duration(cls):
        if cls._llm_duration is None:
            meter = get_meter()
            if meter is None:
                return _NOOP_INSTRUMENT
            cls._llm_duration = meter.create_histogram(
                "claw.llm.duration_ms",
                description="LLM call duration in milliseconds",
                unit="ms",
            )
        return cls._llm_duration

    @classmethod
    def tool_duration(cls):
        if cls._tool_duration is None:
            meter = get_meter()
            if meter is None:
                return _NOOP_INSTRUMENT
            cls._tool_duration = meter.create_histogram(
                "claw.tool.duration_ms",
                description="Tool execution duration in milliseconds",
                unit="ms",
            )
        return cls._tool_duration

    @classmethod
    def memory_ops(cls):
        if cls._memory_ops is None:
            meter = get_meter()
            if meter is None:
                return _NOOP_INSTRUMENT
            cls._memory_ops = meter.create_counter(
                "claw.memory.operations",
                description="Number of memory operations",
            )
        return cls._memory_ops

    @classmethod
    def plan_generated(cls):
        if cls._plan_generated is None:
            meter = get_meter()
            if meter is None:
                return _NOOP_INSTRUMENT
            cls._plan_generated = meter.create_counter(
                "claw.plan.generated",
                description="Number of plans generated",
            )
        return cls._plan_generated


def instrument_fastapi(app):
    """Auto-instrument FastAPI with OpenTelemetry if available."""
    if not _initialized:
        return
    try:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

        FastAPIInstrumentor.instrument_app(app)
        logger.info("FastAPI instrumented with OpenTelemetry")
    except ImportError:
        logger.debug("opentelemetry-instrumentation-fastapi not installed")


def instrument_httpx():
    """Auto-instrument httpx with OpenTelemetry if available."""
    if not _initialized:
        return
    try:
        from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

        HTTPXClientInstrumentor().instrument()
        logger.info("httpx instrumented with OpenTelemetry")
    except ImportError:
        logger.debug("opentelemetry-instrumentation-httpx not installed")
