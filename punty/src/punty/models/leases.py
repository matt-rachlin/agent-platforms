"""Local inference resource leases (Model Gateway specification section 11).

The gateway asks this manager for permission before it invokes a *local* model; it
never manages GPU processes itself. The manager exists because the GPU on a
single-operator host is shared with workloads the harness did not start and cannot
see: admitting an unbounded number of concurrent local requests would evict or OOM
those workloads as well as our own.

Two independent limits are enforced on every acquisition:

* **Concurrency** — at most ``max_concurrent`` leases are held at once. The default
  is one, i.e. local inference is serialised until an operator raises it deliberately.
* **VRAM budget** — the sum of VRAM claimed by held leases plus the new request must
  fit inside the budget, *and* the new request must fit inside the VRAM actually free
  on the device right now (minus a headroom reserve). The second check is what makes
  the limit safe on a shared GPU: another process' allocation shrinks our budget
  automatically rather than being discovered as an OOM.

Contention is resolved deterministically. In ``REFUSE`` mode a request that cannot be
admitted immediately fails fast with :class:`LocalResourceUnavailable`, which the
gateway treats as a routing failure and may fall back from. In ``QUEUE`` mode
requests are served in strict FIFO ticket order with a bounded wait — a waiter is
only admitted when it is at the head of the queue, so no request can barge ahead of
an earlier one and none can starve.
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from time import time
from typing import Any

from punty.errors import PuntyError
from punty.ids import new_id


class LeaseMode(StrEnum):
    """How a caller wants contention resolved."""

    REFUSE = "refuse"
    QUEUE = "queue"


class LocalResourceUnavailable(PuntyError):
    """The local inference resource could not be leased.

    Carries the reason so the gateway can distinguish "busy right now, a different
    route may work" from "this device can never satisfy this model".
    """

    def __init__(self, detail: str, extra: dict[str, Any] | None = None) -> None:
        super().__init__(
            code="local_resource_unavailable",
            title="Local inference resource unavailable",
            detail=detail,
            status_code=503,
            extra=extra,
        )


@dataclass(frozen=True, slots=True)
class GpuSnapshot:
    total_mib: int
    used_mib: int
    free_mib: int
    source: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "total_mib": self.total_mib,
            "used_mib": self.used_mib,
            "free_mib": self.free_mib,
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class LeaseGrant:
    lease_id: str
    provider: str
    model: str
    vram_mib: int
    exclusive: bool
    acquired_at: float
    waited_ms: int
    ticket: int
    already_resident: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "lease_id": self.lease_id,
            "provider": self.provider,
            "model": self.model,
            "vram_mib": self.vram_mib,
            "exclusive": self.exclusive,
            "waited_ms": self.waited_ms,
            "ticket": self.ticket,
            "already_resident": self.already_resident,
        }


GpuProbe = Callable[[], GpuSnapshot | None]


def nvidia_smi_probe() -> GpuSnapshot | None:
    """Read total/used/free VRAM from ``nvidia-smi``.

    Returns ``None`` on any failure — no GPU, no driver, tool missing, unparseable
    output. A ``None`` snapshot degrades the manager to concurrency-only limiting
    rather than blocking all local inference.
    """
    binary = shutil.which("nvidia-smi")
    if binary is None:
        return None
    try:
        completed = subprocess.run(  # noqa: S603 - fixed argv, no shell, no user input
            [
                binary,
                "--query-gpu=memory.total,memory.used,memory.free",
                "--format=csv,noheader,nounits",
                "--id=0",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    line = completed.stdout.strip().splitlines()[:1]
    if not line:
        return None
    parts = [part.strip() for part in line[0].split(",")]
    if len(parts) != 3:
        return None
    try:
        total, used, free = (int(float(part)) for part in parts)
    except ValueError:
        return None
    return GpuSnapshot(total_mib=total, used_mib=used, free_mib=free, source="nvidia-smi")


@dataclass
class _Held:
    grant: LeaseGrant


@dataclass
class LeaseManagerStats:
    granted: int = 0
    refused: int = 0
    queued: int = 0
    timed_out: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "granted": self.granted,
            "refused": self.refused,
            "queued": self.queued,
            "timed_out": self.timed_out,
        }


class LocalInferenceLeaseManager:
    """Admission control for local model invocations.

    The manager is intentionally ignorant of providers and HTTP. It answers one
    question — may this local request start right now — and records why not.
    """

    def __init__(
        self,
        *,
        max_concurrent: int = 1,
        vram_budget_mib: int | None = None,
        headroom_mib: int = 512,
        default_model_vram_mib: int = 6_144,
        mode: LeaseMode = LeaseMode.REFUSE,
        queue_timeout_seconds: float = 120.0,
        probe: GpuProbe | None = nvidia_smi_probe,
        probe_ttl_seconds: float = 2.0,
    ) -> None:
        if max_concurrent < 1:
            raise ValueError("max_concurrent must be at least 1")
        self.max_concurrent = max_concurrent
        self.vram_budget_mib = vram_budget_mib
        self.headroom_mib = max(0, headroom_mib)
        self.default_model_vram_mib = default_model_vram_mib
        self.mode = mode
        self.queue_timeout_seconds = queue_timeout_seconds
        self.stats = LeaseManagerStats()
        self._probe = probe
        self._probe_ttl = probe_ttl_seconds
        self._probe_cache: tuple[float, GpuSnapshot | None] | None = None
        self._held: dict[str, _Held] = {}
        self._waiting: deque[int] = deque()
        self._next_ticket = 0
        self._condition: asyncio.Condition | None = None
        self._last_refusal: dict[str, Any] = {}

    # -- introspection -------------------------------------------------------

    def gpu(self, *, refresh: bool = False) -> GpuSnapshot | None:
        """Return a short-TTL cached GPU snapshot.

        The TTL exists so that a burst of admission checks does not fork
        ``nvidia-smi`` once per check; it is short enough that another process'
        allocation is noticed within a couple of seconds.
        """
        if self._probe is None:
            return None
        now = time()
        if not refresh and self._probe_cache is not None:
            captured_at, cached = self._probe_cache
            if now - captured_at < self._probe_ttl:
                return cached
        snapshot = self._probe()
        self._probe_cache = (now, snapshot)
        return snapshot

    @property
    def held_vram_mib(self) -> int:
        return sum(item.grant.vram_mib for item in self._held.values())

    @property
    def active_leases(self) -> int:
        return len(self._held)

    @property
    def leased_models(self) -> frozenset[str]:
        """Models currently under lease; their VRAM is not reclaimable."""
        return frozenset(item.grant.model for item in self._held.values())

    def snapshot(self) -> dict[str, Any]:
        gpu = self.gpu()
        return {
            "max_concurrent": self.max_concurrent,
            "active_leases": self.active_leases,
            "waiting": len(self._waiting),
            "held_vram_mib": self.held_vram_mib,
            "vram_budget_mib": self.effective_budget_mib(),
            "headroom_mib": self.headroom_mib,
            "mode": str(self.mode),
            "gpu": gpu.as_dict() if gpu else None,
            "stats": self.stats.as_dict(),
            "leases": [item.grant.as_dict() for item in self._held.values()],
        }

    def effective_budget_mib(self) -> int | None:
        """Ceiling on the harness' *own* total concurrent VRAM footprint, or ``None``.

        This is deliberately not derived from free memory: it bounds how much of the
        card the harness may ever claim for itself, which is the knob an operator
        sharing the GPU actually wants. Whether the request fits *right now* is a
        separate check against reported free memory.
        """
        if self.vram_budget_mib is not None:
            return self.vram_budget_mib
        gpu = self.gpu()
        if gpu is None:
            return None
        return max(0, gpu.total_mib - self.headroom_mib)

    # -- admission -----------------------------------------------------------

    def _get_condition(self) -> asyncio.Condition:
        if self._condition is None:
            self._condition = asyncio.Condition()
        return self._condition

    def _refusal_reason(
        self,
        vram_mib: int,
        *,
        ticket: int | None,
        already_resident: bool = False,
        reclaimable_mib: int = 0,
    ) -> dict[str, Any] | None:
        """Return ``None`` when admissible, otherwise a structured refusal reason.

        ``reclaimable_mib`` is VRAM currently held by the *same local runtime* for
        idle models it will evict on demand. It counts as available because loading
        our model will simply displace them; it is emphatically not the same as the
        VRAM another process holds, which we can never take.
        """
        if len(self._held) >= self.max_concurrent:
            return {
                "reason": "concurrency_limit",
                "detail": (
                    f"{len(self._held)} of {self.max_concurrent} local inference "
                    "leases are already held"
                ),
                "active_leases": len(self._held),
                "max_concurrent": self.max_concurrent,
            }
        budget = self.effective_budget_mib()
        if budget is not None and self.held_vram_mib + vram_mib > budget:
            return {
                "reason": "vram_budget",
                "detail": (
                    f"{vram_mib} MiB requested with {self.held_vram_mib} MiB already "
                    f"leased exceeds the {budget} MiB budget"
                ),
                "requested_mib": vram_mib,
                "held_mib": self.held_vram_mib,
                "budget_mib": budget,
            }
        gpu = self.gpu()
        if not already_resident and gpu is not None:
            obtainable = max(0, gpu.free_mib + reclaimable_mib - self.headroom_mib)
            if vram_mib > obtainable:
                return {
                    "reason": "device_free_vram",
                    "detail": (
                        f"{vram_mib} MiB requested but only {obtainable} MiB is obtainable "
                        f"({gpu.free_mib} MiB free + {reclaimable_mib} MiB reclaimable from "
                        f"idle local models, less {self.headroom_mib} MiB headroom)"
                    ),
                    "requested_mib": vram_mib,
                    "free_mib": gpu.free_mib,
                    "reclaimable_mib": reclaimable_mib,
                    "obtainable_mib": obtainable,
                    "headroom_mib": self.headroom_mib,
                }
        if ticket is not None and self._waiting and self._waiting[0] != ticket:
            return {
                "reason": "queued_behind",
                "detail": f"{self._waiting.index(ticket)} earlier request(s) are queued",
                "queue_position": self._waiting.index(ticket),
            }
        if ticket is None and self._waiting:
            # A refuse-mode request must not barge ahead of already-queued waiters,
            # otherwise contention order stops being deterministic.
            return {
                "reason": "queued_behind",
                "detail": f"{len(self._waiting)} request(s) are already queued",
                "queue_position": len(self._waiting),
            }
        return None

    @property
    def last_refusal(self) -> dict[str, Any]:
        """The most recent structured refusal, for telemetry and tests."""
        return dict(self._last_refusal)

    async def acquire(
        self,
        *,
        provider: str,
        model: str,
        vram_mib: int | None = None,
        mode: LeaseMode | None = None,
        timeout_seconds: float | None = None,
        exclusive: bool = True,
        already_resident: bool = False,
        reclaimable_mib: int = 0,
    ) -> LeaseGrant:
        """Acquire a lease or raise :class:`LocalResourceUnavailable`.

        ``already_resident`` states that the local runtime has these weights loaded
        already, so admitting the request triggers no new allocation. The footprint
        still counts against our own budget — the memory is genuinely ours — but the
        device-free check is skipped, because requiring free VRAM equal to a model
        that is *already in* VRAM would refuse every request to a warm model.
        """
        required = self.default_model_vram_mib if vram_mib is None else max(0, vram_mib)
        effective_mode = self.mode if mode is None else mode
        condition = self._get_condition()
        loop = asyncio.get_running_loop()
        started = loop.time()

        async with condition:
            ticket = self._next_ticket
            self._next_ticket += 1

            if effective_mode is LeaseMode.REFUSE:
                refusal = self._refusal_reason(
                    required,
                    ticket=None,
                    already_resident=already_resident,
                    reclaimable_mib=reclaimable_mib,
                )
                if refusal is not None:
                    self.stats.refused += 1
                    self._last_refusal = {**refusal, "provider": provider, "model": model}
                    raise LocalResourceUnavailable(
                        f"Local inference lease refused for {provider}/{model}: "
                        f"{refusal['detail']}",
                        extra=self._last_refusal,
                    )
                return self._admit(
                    provider, model, required, exclusive, ticket, 0, already_resident
                )

            deadline = started + (
                self.queue_timeout_seconds if timeout_seconds is None else timeout_seconds
            )
            self._waiting.append(ticket)
            self.stats.queued += 1
            try:
                while True:
                    refusal = self._refusal_reason(
                        required,
                        ticket=ticket,
                        already_resident=already_resident,
                        reclaimable_mib=reclaimable_mib,
                    )
                    if refusal is None:
                        break
                    if refusal["reason"] == "device_free_vram" and not self._held:
                        # Nothing we hold can be released to make room: waiting would
                        # block on another process indefinitely. Fail fast instead.
                        self.stats.refused += 1
                        self._last_refusal = {
                            **refusal,
                            "provider": provider,
                            "model": model,
                        }
                        raise LocalResourceUnavailable(
                            f"Local inference lease refused for {provider}/{model}: "
                            f"{refusal['detail']}",
                            extra=self._last_refusal,
                        )
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        self.stats.timed_out += 1
                        self._last_refusal = {
                            **refusal,
                            "reason": "queue_timeout",
                            "provider": provider,
                            "model": model,
                        }
                        raise LocalResourceUnavailable(
                            f"Local inference lease timed out for {provider}/{model} "
                            f"after {deadline - started:.1f}s: {refusal['detail']}",
                            extra=self._last_refusal,
                        )
                    try:
                        await asyncio.wait_for(condition.wait(), remaining)
                    except TimeoutError:
                        continue
            finally:
                if ticket in self._waiting:
                    self._waiting.remove(ticket)
                condition.notify_all()

            waited_ms = int((loop.time() - started) * 1000)
            return self._admit(
                provider, model, required, exclusive, ticket, waited_ms, already_resident
            )

    def _admit(
        self,
        provider: str,
        model: str,
        vram_mib: int,
        exclusive: bool,
        ticket: int,
        waited_ms: int,
        already_resident: bool = False,
    ) -> LeaseGrant:
        grant = LeaseGrant(
            lease_id=new_id("lease"),
            provider=provider,
            model=model,
            vram_mib=vram_mib,
            exclusive=exclusive,
            acquired_at=time(),
            waited_ms=waited_ms,
            ticket=ticket,
            already_resident=already_resident,
        )
        self._held[grant.lease_id] = _Held(grant=grant)
        self.stats.granted += 1
        return grant

    async def release(self, grant: LeaseGrant) -> None:
        condition = self._get_condition()
        async with condition:
            self._held.pop(grant.lease_id, None)
            self._probe_cache = None  # freed VRAM should be visible immediately
            condition.notify_all()

    @asynccontextmanager
    async def lease(
        self,
        *,
        provider: str,
        model: str,
        vram_mib: int | None = None,
        mode: LeaseMode | None = None,
        timeout_seconds: float | None = None,
        exclusive: bool = True,
        already_resident: bool = False,
        reclaimable_mib: int = 0,
    ) -> AsyncIterator[LeaseGrant]:
        grant = await self.acquire(
            provider=provider,
            model=model,
            vram_mib=vram_mib,
            mode=mode,
            timeout_seconds=timeout_seconds,
            exclusive=exclusive,
            already_resident=already_resident,
            reclaimable_mib=reclaimable_mib,
        )
        try:
            yield grant
        finally:
            await self.release(grant)


@dataclass(slots=True)
class LeaseSettings:
    """Operator-facing lease configuration resolved from the environment."""

    enabled: bool = True
    max_concurrent: int = 1
    vram_budget_mib: int | None = None
    headroom_mib: int = 512
    default_model_vram_mib: int = 6_144
    mode: LeaseMode = LeaseMode.REFUSE
    queue_timeout_seconds: float = 120.0
    extra: dict[str, Any] = field(default_factory=dict)

    def build(self, probe: GpuProbe | None = nvidia_smi_probe) -> LocalInferenceLeaseManager:
        return LocalInferenceLeaseManager(
            max_concurrent=self.max_concurrent,
            vram_budget_mib=self.vram_budget_mib,
            headroom_mib=self.headroom_mib,
            default_model_vram_mib=self.default_model_vram_mib,
            mode=self.mode,
            queue_timeout_seconds=self.queue_timeout_seconds,
            probe=probe,
        )
