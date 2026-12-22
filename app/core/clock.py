"""Injectable clock. Business windows (48 h damage claims, 14-day returns...) are
time-dependent, so tests and demos freeze "now" via REFERENCE_NOW."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

# The fictional seed (_DB/seed_data.sql) is written as if "now" were this instant.
# Tests freeze the clock here; demos instead rebase the seed onto the real date
# (see seed_shift and app/db/seed.py) and run on the real clock.
SEED_REFERENCE_NOW = datetime(2026, 11, 19, 18, 0, tzinfo=UTC)


class Clock:
    def __init__(self, frozen: datetime | None = None) -> None:
        if frozen is not None and frozen.tzinfo is None:
            frozen = frozen.replace(tzinfo=UTC)
        self._frozen = frozen

    def now(self) -> datetime:
        return self._frozen or datetime.now(UTC)

    @property
    def is_frozen(self) -> bool:
        return self._frozen is not None


def to_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def iso(value: datetime | None) -> str | None:
    value = to_utc(value)
    return value.strftime("%Y-%m-%dT%H:%M:%SZ") if value else None


def seed_shift(now: datetime | None = None) -> timedelta:
    """Whole days to add to every seed date so the seed's "now" lands on today.

    Whole days keep times of day (deliveries at 21:10, opening hours) plausible;
    rounding keeps the seed's "now" within 12 hours of the real one."""
    now = to_utc(now) or datetime.now(UTC)
    return timedelta(days=round((now - SEED_REFERENCE_NOW) / timedelta(days=1)))
