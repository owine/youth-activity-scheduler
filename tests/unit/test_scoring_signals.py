"""Table-driven tests for the per-signal helpers in ``yas.matching.scoring``.

The helpers are pure functions over duck-typed rows, so plain namespaces stand in
for ``Kid`` and ``Offering``.
"""

from __future__ import annotations

from datetime import date, datetime, time
from types import SimpleNamespace
from typing import Any

import pytest

from yas.db.models._types import DayOfWeek
from yas.matching.scoring import (
    _availability_signal,
    _distance_signal,
    _freshness_signal,
    _price_signal,
    _registration_signal,
)

TODAY = date(2026, 4, 22)


def _kid(**kw: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "availability": {},
        "max_distance_mi": None,
        "max_drive_minutes": None,
        "max_price_cents": None,
    }
    base.update(kw)
    return SimpleNamespace(**base)


def _offering(**kw: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "days_of_week": ["mon"],
        "time_start": time(15, 0),
        "time_end": time(17, 0),
        "price_cents": None,
        "end_date": None,
        "registration_opens_at": None,
        "first_seen": None,
    }
    base.update(kw)
    return SimpleNamespace(**base)


def _win(start: Any, end: Any) -> dict[str, Any]:
    return {"start": start, "end": end}


# ---------------------------------------------------------------------------
# _availability_signal
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("availability", "offering_kw", "expected"),
    [
        pytest.param({}, {}, 0.5, id="no-availability-configured"),
        pytest.param({"mon": [_win("09:00", "20:00")]}, {"time_start": None}, 0.5, id="no-start"),
        pytest.param({"mon": [_win("09:00", "20:00")]}, {"time_end": None}, 0.5, id="no-end"),
        pytest.param({"mon": [_win("09:00", "20:00")]}, {"days_of_week": []}, 0.5, id="no-days"),
        pytest.param({"mon": [_win("14:00", "18:00")]}, {}, 1.0, id="inside-window"),
        pytest.param({"mon": [_win("15:00", "17:00")]}, {}, 1.0, id="exact-hh-mm-window"),
        pytest.param({"mon": [_win("15:00:00", "17:00:00")]}, {}, 1.0, id="exact-hh-mm-ss"),
        pytest.param({"mon": [_win("14:00", "17:00")]}, {}, 1.0, id="hh-mm-end-equals-end"),
        pytest.param({"mon": [_win("15:00", "18:00")]}, {}, 1.0, id="hh-mm-start-equals-start"),
        pytest.param({"mon": [_win("15:30", "18:00")]}, {}, 0.0, id="starts-before-window"),
        pytest.param({"mon": [_win("14:00", "16:59")]}, {}, 0.0, id="ends-after-window"),
        pytest.param({"tue": [_win("00:00", "23:59")]}, {}, 0.0, id="other-day-only"),
        pytest.param({"MON": [_win("14:00", "18:00")]}, {}, 1.0, id="day-key-case-folded"),
        pytest.param(
            {"mon": [_win("14:00", "18:00")]},
            {"days_of_week": [DayOfWeek.mon]},
            1.0,
            id="enum-days",
        ),
        pytest.param({"mon": None}, {}, 0.0, id="null-slot-list"),
        pytest.param({"mon": [_win(None, "18:00")]}, {}, 0.0, id="slot-missing-start"),
        pytest.param({"mon": [_win("14:00", "")]}, {}, 0.0, id="slot-blank-end"),
        pytest.param(
            {"mon": [_win("06:00", "07:00"), _win("14:00", "18:00")]},
            {},
            1.0,
            id="second-slot-fits",
        ),
        pytest.param({"mon": [_win("3pm", "5pm")]}, {}, 0.0, id="unparseable-window-skipped"),
        pytest.param({"mon": [_win(1500, 1700)]}, {}, 0.0, id="non-string-window-skipped"),
        pytest.param(
            {"mon": [_win("3pm", "5pm"), _win("14:00", "18:00")]},
            {},
            1.0,
            id="bad-slot-does-not-hide-good-one",
        ),
    ],
)
def test_availability_signal(
    availability: dict[str, Any], offering_kw: dict[str, Any], expected: float
) -> None:
    kid = _kid(availability=availability)
    assert _availability_signal(kid, _offering(**offering_kw)) == expected


# ---------------------------------------------------------------------------
# _price_signal
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("max_price", "price", "expected"),
    [
        pytest.param(None, 50_000, 1.0, id="no-kid-cap"),
        pytest.param(10_000, None, 1.0, id="unknown-price"),
        pytest.param(10_000, 9_999, 1.0, id="under-cap"),
        pytest.param(10_000, 10_000, 1.0, id="at-cap"),
        pytest.param(10_000, 12_500, 0.75, id="quarter-over"),
        pytest.param(10_000, 15_000, 0.5, id="half-over"),
        pytest.param(10_000, 20_000, 0.0, id="double-cap"),
        pytest.param(10_000, 30_000, 0.0, id="beyond-double"),
        pytest.param(0, 0, 1.0, id="free-with-zero-cap"),
        pytest.param(0, 1, 0.0, id="any-price-over-zero-cap"),
    ],
)
def test_price_signal(max_price: int | None, price: int | None, expected: float) -> None:
    kid = _kid(max_price_cents=max_price)
    assert _price_signal(kid, _offering(price_cents=price)) == pytest.approx(expected)


# ---------------------------------------------------------------------------
# _distance_signal — drive-time branch (and its fall-through to miles)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("drive_cap", "drive_minutes", "miles", "expected"),
    [
        # cap 60 → full credit up to 18 min (30%), zero at 60, linear between.
        pytest.param(60, 0.0, None, 1.0, id="zero-minutes"),
        pytest.param(60, 18.0, None, 1.0, id="at-30pct-threshold"),
        pytest.param(60, 39.0, None, 0.5, id="midway-decay"),
        pytest.param(60, 49.5, None, 0.25, id="three-quarter-decay"),
        pytest.param(60, 60.0, None, 0.0, id="at-cap"),
        pytest.param(60, 95.0, None, 0.0, id="beyond-cap"),
        # Drive time wins over miles when both are known.
        pytest.param(60, 10.0, 999.0, 1.0, id="drive-time-overrides-miles"),
        # Fall through to miles: kid cap 10 mi → full credit at ≤3 mi.
        pytest.param(60, None, 2.0, 1.0, id="no-minutes-uses-miles"),
        pytest.param(None, 10.0, 10.0, 0.0, id="no-drive-cap-uses-miles"),
        pytest.param(0, 10.0, 2.0, 1.0, id="zero-drive-cap-uses-miles"),
    ],
)
def test_distance_signal_drive_time(
    drive_cap: int | None, drive_minutes: float | None, miles: float | None, expected: float
) -> None:
    kid = _kid(max_drive_minutes=drive_cap, max_distance_mi=10.0)
    got = _distance_signal(kid, _offering(), miles, None, drive_minutes)
    assert got == pytest.approx(expected)


@pytest.mark.parametrize(
    ("kid_cap", "household_cap", "miles", "expected"),
    [
        pytest.param(None, None, 5.0, 0.5, id="no-cap-anywhere"),
        pytest.param(10.0, None, None, 0.5, id="unknown-distance"),
        pytest.param(0.0, None, 1.0, 0.5, id="zero-cap"),
        pytest.param(None, 20.0, 6.0, 1.0, id="household-default-cap"),
        pytest.param(10.0, 100.0, 10.0, 0.0, id="kid-cap-beats-household"),
    ],
)
def test_distance_signal_miles(
    kid_cap: float | None, household_cap: float | None, miles: float | None, expected: float
) -> None:
    kid = _kid(max_distance_mi=kid_cap)
    assert _distance_signal(kid, _offering(), miles, household_cap) == pytest.approx(expected)


# ---------------------------------------------------------------------------
# _registration_signal / _freshness_signal
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("opens", "end_date", "expected"),
    [
        pytest.param(None, date(2026, 4, 21), 0.0, id="already-ended"),
        pytest.param(None, None, 0.5, id="unknown-opening"),
        pytest.param(date(2026, 4, 22), None, 1.0, id="opens-today-as-date"),
        pytest.param(datetime(2026, 4, 1, 9), None, 1.0, id="already-open"),
        pytest.param(date(2026, 4, 29), None, 0.8, id="within-week"),
        pytest.param(date(2026, 5, 22), None, 0.6, id="within-month"),
        pytest.param(date(2026, 5, 23), None, 0.4, id="beyond-month"),
    ],
)
def test_registration_signal(
    opens: date | datetime | None, end_date: date | None, expected: float
) -> None:
    offering = _offering(registration_opens_at=opens, end_date=end_date)
    assert _registration_signal(offering, today=TODAY) == expected


@pytest.mark.parametrize(
    ("first_seen", "expected"),
    [
        pytest.param(None, 0.5, id="unknown"),
        pytest.param(date(2026, 4, 23), 1.0, id="future-as-date"),
        pytest.param(datetime(2026, 4, 22, 8), 1.0, id="today"),
        pytest.param(date(2026, 3, 23), 0.5, id="thirty-days"),
        pytest.param(date(2026, 2, 21), 0.0, id="sixty-days"),
    ],
)
def test_freshness_signal(first_seen: date | datetime | None, expected: float) -> None:
    offering = _offering(first_seen=first_seen)
    assert _freshness_signal(offering, today=TODAY) == pytest.approx(expected)
