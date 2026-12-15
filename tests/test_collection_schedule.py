import importlib.util
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo

import pytest


def schedule():
    assert importlib.util.find_spec("src.collection_schedule"), (
        "Collection schedule is missing"
    )
    from src.collection_schedule import expected_collection_slots

    return expected_collection_slots


def utc(value):
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)


def test_expected_slots_include_both_window_endpoints_and_missing_runs():
    slots = schedule()
    # Local collection crosses midnight even though all three UTC instants
    # fall on the same day. No manifest storage is consulted.
    start = utc("2026-12-15T03:00:00")
    cutoff = utc("2026-12-15T11:00:00")
    clocks = [time(5), time(1), time(21), time(1), time(6)]
    assert slots(start, cutoff, clocks) == (
        start,
        utc("2026-12-15T07:00:00"),
        cutoff,
    )
    assert slots(cutoff, cutoff, clocks) == (cutoff,)


def test_expected_slots_skip_spring_forward_gap():
    slots = schedule()
    assert slots(
        utc("2026-03-08T06:00:00"),
        utc("2026-03-08T10:00:00"),
        [time(1, 30), time(2, 30), time(3, 30)],
    ) == (utc("2026-03-08T07:30:00"), utc("2026-03-08T08:30:00"))


def test_expected_slots_preserve_distinct_fall_back_folds():
    slots = schedule()
    chicago = ZoneInfo("America/Chicago")
    first = datetime(2026, 11, 1, 1, 30, tzinfo=chicago, fold=0)
    second = first.replace(fold=1)
    assert slots(first, second, [time(1, 30)]) == (
        utc("2026-11-01T06:30:00"),
        utc("2026-11-01T07:30:00"),
    )
    assert slots(second, second, [time(1, 30)]) == (utc("2026-11-01T07:30:00"),)
    with pytest.raises(ValueError, match="starts after"):
        slots(second, first, [time(1, 30)])


def test_expected_slots_require_unambiguous_configuration():
    slots = schedule()
    cutoff = utc("2026-12-15T11:00:00")
    with pytest.raises(ValueError, match="timezone"):
        slots(cutoff.replace(tzinfo=None), cutoff, [time(5)])
    with pytest.raises(ValueError, match="without offsets"):
        slots(cutoff, cutoff, [time(5, tzinfo=timezone.utc)])
    with pytest.raises(ValueError, match="wall-clock"):
        slots(cutoff, cutoff, [])
