from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from src import daily_snapshot


CUTOFF = datetime(2026, 12, 15, 11, tzinfo=timezone.utc)


def intake():
    assert hasattr(daily_snapshot, "freeze_from_collection_runs"), (
        "Snapshot intake is missing"
    )
    return daily_snapshot.freeze_from_collection_runs


def collection(started_at, sources, observations):
    return {
        "run": {"started_at": started_at.isoformat(), "sources": sources},
        "observations": observations,
    }


def result(observed_at, status, *revisions):
    return {
        "status": status,
        "observed_at": observed_at.isoformat(),
        "revision_ids": revisions,
    }


def test_intake_keeps_earliest_confirmed_revision_and_uses_coverage_at_cutoff():
    freeze = intake()
    early = CUTOFF - timedelta(hours=4)
    latest = CUTOFF - timedelta(hours=1)
    late = CUTOFF + timedelta(minutes=1)
    earlier = collection(
        early,
        ["feed", "retrying"],
        {
            "feed": result(early, "confirmed", "same", "older-only"),
            "retrying": result(early, "confirmed", "old-retry"),
        },
    )
    newer = collection(
        latest,
        ["feed", "retrying", "failed", "unknown"],
        {
            "feed": result(CUTOFF, "confirmed", "same", "new"),
            "retrying": result(late, "confirmed", "late-revision"),
            "failed": result(CUTOFF, "fetch_failed", "never-committed"),
            "unknown": result(latest, "confirmed", "unapproved"),
        },
    )
    future = collection(late, ["feed"], {"feed": result(late, "confirmed", "future")})
    with (
        patch.object(daily_snapshot, "read_snapshot", return_value=None),
        patch.object(daily_snapshot, "freeze_snapshot") as write,
    ):
        freeze(
            "shadow",
            CUTOFF,
            [newer, future, earlier],
            expected_sources=["feed", "retrying", "failed", "no-result"],
            policy_version="v1",
        )
    write.assert_called_once_with(
        "shadow",
        CUTOFF,
        {"same": early, "older-only": early, "new": CUTOFF, "old-retry": early},
        {
            "feed": "confirmed",
            "retrying": "pending",
            "failed": "fetch_failed",
            "no-result": "pending",
        },
        "v1",
    )


def test_intake_preserves_an_existing_snapshot_and_requires_a_source_roster():
    freeze = intake()
    existing = {"id": "frozen"}
    with patch.object(daily_snapshot, "read_snapshot", return_value=existing):
        assert (
            freeze("shadow", CUTOFF, [{}], expected_sources=[], policy_version="v2")
            == existing
        )

    with patch.object(daily_snapshot, "read_snapshot", return_value=None):
        with pytest.raises(ValueError, match="expected sources"):
            freeze("shadow", CUTOFF, [], expected_sources=[], policy_version="v1")


def test_intake_treats_conflicting_or_impossible_source_timing_conservatively():
    freeze = intake()
    first = collection(CUTOFF, ["feed"], {"feed": result(CUTOFF, "confirmed")})
    second = collection(CUTOFF, ["feed"], {"feed": result(CUTOFF, "fetch_failed")})
    with (
        patch.object(daily_snapshot, "read_snapshot", return_value=None),
        patch.object(daily_snapshot, "freeze_snapshot") as write,
    ):
        freeze(
            "shadow",
            CUTOFF,
            [first, second],
            expected_sources=["feed"],
            policy_version="v1",
        )
        write.assert_called_once_with("shadow", CUTOFF, {}, {"feed": "pending"}, "v1")
        bad = collection(
            CUTOFF,
            ["feed"],
            {"feed": result(CUTOFF - timedelta(seconds=1), "confirmed")},
        )
        with pytest.raises(ValueError, match="observation time"):
            freeze(
                "shadow", CUTOFF, [bad], expected_sources=["feed"], policy_version="v1"
            )
