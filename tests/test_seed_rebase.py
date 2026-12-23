"""Rebasing the demo seed onto today's date (scripts/load_seed.py with a real clock)."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from app.core.clock import SEED_REFERENCE_NOW, seed_shift
from app.db.seed import read_reference_rows
from tests.conftest import SEED_SOURCE


def _by(rows, key, value):
    return next(r for r in rows if r[key] == value)


def test_shift_is_whole_days_to_today():
    assert seed_shift(SEED_REFERENCE_NOW) == timedelta(0)
    assert seed_shift(datetime(2026, 12, 7, 15, 0, tzinfo=UTC)) == timedelta(days=18)  # 17 d 21 h rounds up
    assert seed_shift(datetime(2026, 12, 7, 5, 0, tzinfo=UTC)) == timedelta(days=17)


def test_rebase_moves_scenario_dates_but_not_calendar_facts():
    shift = timedelta(days=18)
    base, moved = read_reference_rows(SEED_SOURCE), read_reference_rows(SEED_SOURCE, shift)

    order = _by(base["orders"], "order_number", "WA-100107")
    order_moved = _by(moved["orders"], "order_number", "WA-100107")
    assert order_moved["placed_at"] - order["placed_at"] == shift

    fall, fall_moved = _by(base["promotions"], "code", "FALL10"), _by(moved["promotions"], "code", "FALL10")
    assert fall_moved["ends_at"] - fall["ends_at"] == shift

    # Holidays and birth dates are calendar facts: unchanged.
    assert base["store_hours_exceptions"] == moved["store_hours_exceptions"]
    assert any(r["exception_date"] == date(2026, 12, 25) for r in moved["store_hours_exceptions"])
    assert [c["date_of_birth"] for c in base["customers"]] == [c["date_of_birth"] for c in moved["customers"]]

    # ISO dates inside JSON payloads move too.
    privacy = next(r for r in moved["audit_logs"] if r["action"] == "privacy.submit_request")
    assert privacy["after_state"]["due_by"] == "2026-12-20"
