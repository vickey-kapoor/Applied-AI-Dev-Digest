import importlib.util
import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from unittest.mock import Mock, patch

import pytest


START = datetime(2026, 12, 15, 12, 30, tzinfo=timezone.utc)
CUTOFF = START + timedelta(hours=1)
DAY = date(2026, 12, 15)
NAMESPACE = "shadow-fixture"


@pytest.fixture
def recovery():
    if importlib.util.find_spec("src.shadow_recovery") is None:
        return None
    from src import shadow_recovery

    return shadow_recovery


def _adapters(recovery, action=None):
    from src.recovery_decision import RecoveryAction, RecoveryState
    from src.recovery_lease import RecoveryLease

    if action is None:
        action = RecoveryAction.COLLECT
    lease = RecoveryLease("isolated", "record", action, START + timedelta(minutes=5))
    return recovery.ShadowRecoveryAdapters(
        read_state=Mock(return_value=RecoveryState(False, False)),
        claim=Mock(return_value=lease),
        release=Mock(return_value=True),
        collect=Mock(return_value=True),
        prepare=Mock(return_value=True),
        clock=Mock(return_value=START),
    )


def _run(recovery, adapters, namespace=NAMESPACE, retry_budget=1):
    return recovery.run_shadow_recovery(
        namespace,
        window_start=START,
        cutoff=CUTOFF,
        lease_for=timedelta(minutes=5),
        adapters=adapters,
        retry_budget=retry_budget,
    )


def test_shadow_recovery_runs_only_one_eligible_retry(recovery):
    assert recovery is not None
    from src.recovery_decision import RecoveryAction, RecoveryState

    missing = RecoveryState(False, False)
    for action, state, after_claim in (
        (RecoveryAction.COLLECT, missing, replace(missing, collection_retries=1)),
        (
            RecoveryAction.PREPARE,
            replace(missing, frozen_snapshot=True),
            replace(missing, frozen_snapshot=True, preparation_retries=1),
        ),
    ):
        adapters = _adapters(recovery, action)
        adapters.read_state.side_effect = [state, after_claim]
        report = _run(recovery, adapters)
        assert report == recovery.ShadowRecoveryReport(DAY, action, "completed")
        assert [call.args for call in adapters.read_state.call_args_list] == [
            (NAMESPACE, DAY)
        ] * 2
        lease = adapters.claim.return_value
        adapters.release.assert_called_once_with(lease)
        worker = (
            adapters.collect if action == RecoveryAction.COLLECT else adapters.prepare
        )
        worker.assert_called_once_with(NAMESPACE, DAY, lease)
        other = (
            adapters.prepare if action == RecoveryAction.COLLECT else adapters.collect
        )
        other.assert_not_called()
        assert adapters.claim.call_args.kwargs["retry_budget"] == 1


def test_shadow_recovery_observes_closed_recovery_and_lost_leases(recovery):
    assert recovery is not None
    from src.recovery_decision import (
        Delivery,
        Preparation,
        RecoveryAction,
        RecoveryState,
    )

    missing = RecoveryState(False, False)
    for state, action in (
        (replace(missing, delivery=Delivery.AMBIGUOUS), RecoveryAction.HOLD),
        (replace(missing, preparation=Preparation.READY), RecoveryAction.NONE),
        (replace(missing, collection_retries=1), RecoveryAction.NONE),
        (replace(missing, archive_pending=True), RecoveryAction.RECONCILE_ARCHIVE),
    ):
        adapters = _adapters(recovery)
        adapters.read_state.return_value = state
        assert _run(recovery, adapters) == recovery.ShadowRecoveryReport(
            DAY, action, "observed"
        )
        adapters.claim.assert_not_called()
        adapters.collect.assert_not_called()
        adapters.prepare.assert_not_called()
    adapters = _adapters(recovery)
    adapters.claim.return_value = None
    assert _run(recovery, adapters).outcome == "not_acquired"
    adapters.collect.assert_not_called()
    adapters.release.assert_not_called()

    for changed in ("ready", "expired", "mismatch"):
        adapters = _adapters(recovery)
        if changed == "ready":
            adapters.read_state.side_effect = [
                missing,
                replace(missing, preparation=Preparation.READY),
            ]
        if changed == "expired":
            adapters.clock.side_effect = [START, START + timedelta(minutes=5)]
        if changed == "mismatch":
            adapters.claim.return_value = replace(
                adapters.claim.return_value, action=RecoveryAction.PREPARE
            )
        assert _run(recovery, adapters).outcome == "no_longer_eligible"
        adapters.collect.assert_not_called()
        adapters.release.assert_called_once()


def test_shadow_recovery_returns_redacted_faults_and_always_releases(recovery):
    assert recovery is not None
    for broken, outcome in (
        ("read_state", "state_unavailable"),
        ("claim", "lease_failed"),
        ("collect", "retry_failed"),
        ("release", "release_failed"),
    ):
        adapters = _adapters(recovery)
        getattr(adapters, broken).side_effect = OSError("private provider details")
        report = _run(recovery, adapters)
        assert report.outcome == outcome
        assert "private" not in repr(report)
        if broken == "collect":
            adapters.release.assert_called_once()
    for declined, expected in (
        ("collect", "retry_failed"),
        ("release", "release_failed"),
    ):
        adapters = _adapters(recovery)
        getattr(adapters, declined).return_value = False
        assert _run(recovery, adapters).outcome == expected
    adapters = _adapters(recovery)
    with pytest.raises(ValueError, match="explicit shadow"):
        _run(recovery, adapters, namespace="production")
    adapters.clock.assert_not_called()
    adapters.clock.return_value = START.replace(tzinfo=None)
    with pytest.raises(ValueError, match="timezone"):
        _run(recovery, adapters)


def test_shadow_recovery_uses_real_lease_budget_without_network(recovery):
    assert recovery is not None
    from src import recovery_lease

    records = {}

    def insert(key, value, ttl):
        if key in records:
            return False
        records[key] = json.dumps(value)
        return True

    def compare_and_set(key, expected, value, ttl):
        if records.get(key) != expected:
            return False
        records[key] = json.dumps(value)
        return True

    adapters = replace(
        _adapters(recovery),
        claim=recovery_lease.claim_recovery,
        release=recovery_lease.release_recovery,
    )
    with (
        patch.object(recovery_lease, "kv_get_raw", side_effect=records.get),
        patch.object(recovery_lease, "kv_set_if_absent", side_effect=insert),
        patch.object(recovery_lease, "kv_compare_and_set", side_effect=compare_and_set),
    ):
        assert _run(recovery, adapters).outcome == "completed"
        # The stage remains missing. The durable budget prevents another run
        # even when the stage reader does not know about the lease counter.
        assert _run(recovery, adapters).outcome == "not_acquired"
    adapters.collect.assert_called_once()
    adapters.prepare.assert_not_called()
    ledger = json.loads(next(iter(records.values())))
    assert ledger["lease"] is None
    assert ledger["collection_retries"] == 1
