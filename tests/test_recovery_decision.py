import importlib.util
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest


START = datetime(2026, 12, 15, 12, 30, tzinfo=timezone.utc)
CUTOFF = START + timedelta(hours=1)


@pytest.fixture
def recovery():
    # The frozen comparison also executes new application tests on the base.
    if importlib.util.find_spec("src.recovery_decision") is None:
        return None
    from src import recovery_decision

    return recovery_decision


def test_recovery_reuses_completed_work_and_enforces_stage_budgets(recovery):
    assert recovery is not None
    base = recovery.RecoveryState(collection_complete=False, frozen_snapshot=False)

    def decide(state, now=START):
        return recovery.decide_recovery(
            state, now=now, window_start=START, cutoff=CUTOFF
        )

    action = recovery.RecoveryAction
    assert decide(base) == action.COLLECT
    assert decide(replace(base, collection_retries=1)) == action.NONE
    assert (
        decide(replace(base, frozen_snapshot=True, collection_retries=1))
        == action.PREPARE
    )
    completed = replace(base, collection_complete=True)
    assert decide(completed) == action.PREPARE
    failed = replace(
        completed, preparation=recovery.Preparation.FAILED, preparation_retries=1
    )
    assert decide(failed) == action.NONE
    assert decide(failed, CUTOFF) == action.MARK_MISSED
    assert decide(base, START - timedelta(seconds=1)) == action.NONE
    for status in (recovery.Preparation.READY, recovery.Preparation.RUNNING):
        assert decide(replace(completed, preparation=status), CUTOFF) == action.NONE


def test_recovery_keeps_delivery_closed_and_repairs_archive_after_cutoff(recovery):
    assert recovery is not None
    delivery = recovery.Delivery
    action = recovery.RecoveryAction
    for status, expected in (
        (delivery.CLAIMED, action.HOLD),
        (delivery.SENDING, action.HOLD),
        (delivery.AMBIGUOUS, action.HOLD),
        (delivery.DELIVERED, action.NONE),
        (delivery.SKIPPED, action.NONE),
        (delivery.MISSED, action.NONE),
    ):
        base = recovery.RecoveryState(False, False, delivery=status)
        for pending, outcome in ((False, expected), (True, action.RECONCILE_ARCHIVE)):
            state = replace(base, archive_pending=pending)
            assert (
                recovery.decide_recovery(
                    state,
                    now=CUTOFF + timedelta(hours=5),
                    window_start=START,
                    cutoff=CUTOFF,
                )
                == outcome
            )


def test_recovery_validates_windows_and_compares_dst_instants(recovery):
    assert recovery is not None
    state = recovery.RecoveryState(False, False)
    chicago = ZoneInfo("America/Chicago")
    early = datetime(2026, 11, 1, 1, 45, tzinfo=chicago)
    late = datetime(2026, 11, 1, 1, 15, tzinfo=chicago, fold=1)
    assert (
        recovery.decide_recovery(state, now=late, window_start=early, cutoff=late)
        == recovery.RecoveryAction.MARK_MISSED
    )

    for kwargs, error in [
        ({"now": START.replace(tzinfo=None)}, "timezone"),
        ({"window_start": CUTOFF}, "end after"),
        ({"retry_budget": -1}, "negative"),
    ]:
        options = {"now": START, "window_start": START, "cutoff": CUTOFF}
        options.update(kwargs)
        with pytest.raises(ValueError, match=error):
            recovery.decide_recovery(state, **options)

    with pytest.raises(ValueError, match="Unknown"):
        recovery.decide_recovery(
            replace(state, delivery="unknown"),
            now=START,
            window_start=START,
            cutoff=CUTOFF,
        )
