"""Timezone-safe recurrence calculations for durable schedules.

All persisted instants are canonical fixed-width UTC strings. Daily schedules keep
their IANA zone and wall-clock time; each occurrence is derived from that pair rather
than by adding 24 hours, so daylight-saving transitions cannot shift the local time.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from punty.scheduling.models import (
    DailySchedule,
    IntervalSchedule,
    OnceSchedule,
    ScheduleTiming,
)


def parse_instant(value: str) -> datetime:
    raw = value.strip()
    try:
        parsed = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
    except ValueError as error:
        raise ValueError(f"invalid RFC 3339 timestamp: {value}") from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("schedule timestamps must include a UTC offset")
    return parsed.astimezone(UTC)


def format_instant(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("cannot format a naive schedule timestamp")
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def interval_delta(spec: IntervalSchedule) -> timedelta:
    return timedelta(**{spec.unit: spec.every})


def initial_next_run(spec: ScheduleTiming, now: datetime) -> datetime:
    now = _aware_utc(now)
    if isinstance(spec, OnceSchedule):
        run_at = parse_instant(spec.run_at)
        if run_at <= now:
            raise ValueError("one-time run_at must be in the future")
        return run_at
    if isinstance(spec, IntervalSchedule):
        delta = interval_delta(spec)
        if spec.start_at is None:
            return now + delta
        start = parse_instant(spec.start_at)
        return start if start > now else _advance_past(start, delta, now)
    return next_daily_after(spec, now)


def next_after_claim(
    spec: ScheduleTiming,
    scheduled_for: datetime,
    claimed_at: datetime,
) -> datetime | None:
    scheduled_for = _aware_utc(scheduled_for)
    claimed_at = _aware_utc(claimed_at)
    if isinstance(spec, OnceSchedule):
        return None
    if isinstance(spec, IntervalSchedule):
        return _advance_past(scheduled_for, interval_delta(spec), claimed_at)
    return next_daily_after(spec, claimed_at)


def next_daily_after(spec: DailySchedule, after: datetime) -> datetime:
    after = _aware_utc(after)
    zone = ZoneInfo(spec.timezone)
    wall_time = time.fromisoformat(spec.local_time)
    local_date = after.astimezone(zone).date()
    # A Gregorian timezone transition can make one local wall time nonexistent.
    # Search forward rather than silently changing the requested time on that day.
    for day_offset in range(0, 370):
        candidate = _valid_local_candidate(local_date + timedelta(days=day_offset), wall_time, zone)
        if candidate is not None and candidate > after:
            return candidate
    raise ValueError("could not find a valid daily occurrence in the next year")


def _valid_local_candidate(day: date, wall_time: time, zone: ZoneInfo) -> datetime | None:
    naive = datetime.combine(day, wall_time)
    # Ambiguous fall-back times deliberately use fold=0 (the first occurrence), so a
    # daily definition dispatches once rather than twice on that local calendar day.
    local = naive.replace(tzinfo=zone, fold=0)
    utc_candidate = local.astimezone(UTC)
    round_trip = utc_candidate.astimezone(zone).replace(tzinfo=None)
    if round_trip != naive:
        return None
    return utc_candidate


def _advance_past(origin: datetime, delta: timedelta, after: datetime) -> datetime:
    if origin > after:
        return origin
    steps = ((after - origin) // delta) + 1
    return origin + steps * delta


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("scheduler clock must be timezone-aware")
    return value.astimezone(UTC)


__all__ = [
    "format_instant",
    "initial_next_run",
    "interval_delta",
    "next_after_claim",
    "next_daily_after",
    "parse_instant",
]
