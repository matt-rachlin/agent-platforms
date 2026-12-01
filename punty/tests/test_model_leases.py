"""GPU/VRAM lease behaviour under contention.

Every test here injects a fake GPU probe, so the suite is deterministic and passes on
a machine with no GPU at all. The live counterpart that drives a real Ollama model
lives in ``test_live_local_models.py``.
"""

from __future__ import annotations

import asyncio

import pytest

from punty.models.leases import (
    GpuSnapshot,
    LeaseMode,
    LocalInferenceLeaseManager,
    LocalResourceUnavailable,
    nvidia_smi_probe,
)


def fixed_probe(free_mib: int, total_mib: int = 12_288):
    def probe() -> GpuSnapshot:
        return GpuSnapshot(
            total_mib=total_mib,
            used_mib=total_mib - free_mib,
            free_mib=free_mib,
            source="test",
        )

    return probe


async def test_second_concurrent_lease_is_refused_not_granted() -> None:
    """The headline guarantee: one lease at a time, the second never gets the GPU."""
    manager = LocalInferenceLeaseManager(
        max_concurrent=1, probe=fixed_probe(12_000), default_model_vram_mib=6_144
    )
    first = await manager.acquire(provider="ollama", model="qwen3:8b")
    assert manager.active_leases == 1

    with pytest.raises(LocalResourceUnavailable) as raised:
        await manager.acquire(provider="ollama", model="qwen3:8b")

    assert raised.value.extra is not None
    assert raised.value.extra["reason"] == "concurrency_limit"
    # The refusal must not have leaked a partial grant.
    assert manager.active_leases == 1
    assert manager.held_vram_mib == 6_144
    assert manager.stats.granted == 1
    assert manager.stats.refused == 1

    await manager.release(first)
    second = await manager.acquire(provider="ollama", model="qwen3:8b")
    assert manager.active_leases == 1
    await manager.release(second)
    assert manager.active_leases == 0


async def test_concurrent_gather_admits_exactly_one() -> None:
    """Ten simultaneous acquisitions produce exactly one grant and nine refusals."""
    manager = LocalInferenceLeaseManager(max_concurrent=1, probe=fixed_probe(12_000))

    async def attempt(index: int) -> str:
        try:
            grant = await manager.acquire(provider="ollama", model=f"model-{index}")
        except LocalResourceUnavailable:
            return "refused"
        await asyncio.sleep(0.01)
        await manager.release(grant)
        return "granted"

    results = await asyncio.gather(*(attempt(index) for index in range(10)))
    assert results.count("granted") == 1
    assert results.count("refused") == 9


async def test_vram_budget_refuses_a_model_larger_than_free_device_memory() -> None:
    """A model that does not fit in the *device's* free VRAM is refused, not attempted.

    This is the shared-GPU case: another process holds most of the card, so admitting
    the request would OOM both workloads.
    """
    manager = LocalInferenceLeaseManager(
        max_concurrent=4, probe=fixed_probe(free_mib=1_024), headroom_mib=512
    )
    with pytest.raises(LocalResourceUnavailable) as raised:
        await manager.acquire(provider="ollama", model="qwen3:8b", vram_mib=6_144)
    assert raised.value.extra is not None
    assert raised.value.extra["reason"] == "device_free_vram"
    assert manager.active_leases == 0


async def test_operator_vram_budget_caps_our_own_total_footprint() -> None:
    """Concurrency above one is allowed only while our summed footprint fits the budget.

    The budget is the operator's answer to "how much of my shared card may the
    harness ever claim", independent of what happens to be free at this instant.
    """
    manager = LocalInferenceLeaseManager(
        max_concurrent=4,
        vram_budget_mib=6_000,
        probe=fixed_probe(free_mib=11_000),
        headroom_mib=512,
    )
    first = await manager.acquire(provider="ollama", model="a", vram_mib=4_000)
    with pytest.raises(LocalResourceUnavailable) as raised:
        await manager.acquire(provider="ollama", model="b", vram_mib=4_000)
    assert raised.value.extra is not None
    assert raised.value.extra["reason"] == "vram_budget"
    await manager.release(first)


async def test_queue_mode_serves_waiters_in_deterministic_fifo_order() -> None:
    """Queued contention is ordered, bounded, and never concurrent."""
    manager = LocalInferenceLeaseManager(
        max_concurrent=1,
        mode=LeaseMode.QUEUE,
        probe=fixed_probe(12_000),
        queue_timeout_seconds=5.0,
    )
    order: list[int] = []
    concurrent = 0
    peak = 0

    async def worker(index: int) -> None:
        nonlocal concurrent, peak
        async with manager.lease(provider="ollama", model=f"m{index}"):
            concurrent += 1
            peak = max(peak, concurrent)
            order.append(index)
            await asyncio.sleep(0.02)
            concurrent -= 1

    # Sequential starts give each worker a strictly increasing queue ticket.
    tasks = []
    for index in range(5):
        tasks.append(asyncio.create_task(worker(index)))
        await asyncio.sleep(0.005)
    await asyncio.gather(*tasks)

    assert order == [0, 1, 2, 3, 4]
    assert peak == 1
    assert manager.stats.granted == 5
    assert manager.stats.refused == 0


async def test_queue_mode_times_out_rather_than_waiting_forever() -> None:
    manager = LocalInferenceLeaseManager(
        max_concurrent=1, mode=LeaseMode.QUEUE, probe=fixed_probe(12_000)
    )
    held = await manager.acquire(provider="ollama", model="held")
    with pytest.raises(LocalResourceUnavailable) as raised:
        await manager.acquire(provider="ollama", model="waiter", timeout_seconds=0.05)
    assert raised.value.extra is not None
    assert raised.value.extra["reason"] == "queue_timeout"
    assert manager.stats.timed_out == 1
    await manager.release(held)


async def test_refuse_mode_does_not_barge_ahead_of_queued_waiters() -> None:
    """A late refuse-mode request cannot take a slot an earlier waiter is owed."""
    manager = LocalInferenceLeaseManager(
        max_concurrent=1, mode=LeaseMode.QUEUE, probe=fixed_probe(12_000)
    )
    held = await manager.acquire(provider="ollama", model="held")
    waiter = asyncio.create_task(
        manager.acquire(provider="ollama", model="waiter", timeout_seconds=5.0)
    )
    await asyncio.sleep(0.02)

    with pytest.raises(LocalResourceUnavailable) as raised:
        await manager.acquire(provider="ollama", model="barger", mode=LeaseMode.REFUSE)
    assert raised.value.extra is not None
    assert raised.value.extra["reason"] in {"concurrency_limit", "queued_behind"}

    await manager.release(held)
    grant = await waiter
    assert grant.model == "waiter", "the earlier waiter, not the barger, gets the GPU"
    await manager.release(grant)


async def test_lease_is_released_when_the_body_raises() -> None:
    manager = LocalInferenceLeaseManager(max_concurrent=1, probe=fixed_probe(12_000))
    with pytest.raises(ZeroDivisionError):
        async with manager.lease(provider="ollama", model="boom"):
            raise ZeroDivisionError
    assert manager.active_leases == 0
    # The GPU is available again immediately, not after a timeout.
    grant = await manager.acquire(provider="ollama", model="next")
    await manager.release(grant)


async def test_without_a_gpu_probe_the_manager_still_limits_concurrency() -> None:
    manager = LocalInferenceLeaseManager(max_concurrent=1, probe=None)
    assert manager.effective_budget_mib() is None
    grant = await manager.acquire(provider="ollama", model="cpu-only", vram_mib=99_999)
    with pytest.raises(LocalResourceUnavailable):
        await manager.acquire(provider="ollama", model="cpu-only")
    await manager.release(grant)


def test_snapshot_reports_budget_and_counters() -> None:
    manager = LocalInferenceLeaseManager(max_concurrent=2, probe=fixed_probe(9_000))
    snapshot = manager.snapshot()
    assert snapshot["max_concurrent"] == 2
    assert snapshot["active_leases"] == 0
    assert snapshot["gpu"]["free_mib"] == 9_000
    assert snapshot["vram_budget_mib"] == 12_288 - 512
    assert snapshot["stats"] == {"granted": 0, "refused": 0, "queued": 0, "timed_out": 0}


def test_nvidia_smi_probe_never_raises() -> None:
    """On a GPU-less host the probe returns None; on this host it returns real numbers."""
    snapshot = nvidia_smi_probe()
    if snapshot is None:
        pytest.skip("no nvidia-smi on this host")
    assert snapshot.total_mib > 0
    assert 0 <= snapshot.free_mib <= snapshot.total_mib
