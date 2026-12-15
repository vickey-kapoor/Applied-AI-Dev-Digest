import importlib.util
import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest


DAY = date(2026, 12, 15)
START = datetime(2026, 12, 15, 12, 30, tzinfo=timezone.utc)
CUTOFF = START + timedelta(hours=1)
LEASE = timedelta(minutes=5)


@pytest.fixture
def lease_store():
    if importlib.util.find_spec("src.recovery_lease") is None:
        return None
    from src import recovery_lease

    return recovery_lease


@pytest.fixture
def redis(lease_store):
    records = {}

    def add(key, value, ttl):
        if key in records:
            return False
        records[key] = json.dumps(value)
        return True

    def cas(key, expected, value, ttl):
        if records.get(key) != expected:
            return False
        records[key] = json.dumps(value)
        return True

    if lease_store is None:
        yield records
        return
    with (
        patch.object(lease_store, "kv_get_raw", side_effect=records.get),
        patch.object(lease_store, "kv_set_if_absent", side_effect=add),
        patch.object(lease_store, "kv_compare_and_set", side_effect=cas),
    ):
        yield records


def _claim(lease_store, state=None, **overrides):
    from src.recovery_decision import RecoveryState

    if state is None:
        state = RecoveryState(False, False)
    options = dict(now=START, window_start=START, cutoff=CUTOFF, lease_for=LEASE)
    options.update(overrides)
    return lease_store.claim_recovery("shadow", DAY, state, **options)


def test_recovery_lease_claim_race_and_per_stage_limit(lease_store, redis):
    assert lease_store is not None
    from src.recovery_decision import RecoveryAction, RecoveryState

    first = _claim(lease_store)
    assert first.action == RecoveryAction.COLLECT
    normal = lease_store.kv_get_raw.side_effect
    # Emulate a concurrent worker that read an empty record just before NX won.
    with patch.object(lease_store, "kv_get_raw", return_value=None):
        assert _claim(lease_store) is None
    assert lease_store.kv_get_raw.side_effect is normal
    assert _claim(lease_store, retry_budget=2) is None
    assert lease_store.release_recovery(first)
    assert _claim(lease_store) is None
    prepared_path = RecoveryState(False, True)
    second = _claim(lease_store, prepared_path)
    assert second.action == RecoveryAction.PREPARE
    assert not lease_store.release_recovery(first)
    assert lease_store.release_recovery(second)
    assert _claim(lease_store, prepared_path) is None
    ledger = json.loads(next(iter(redis.values())))
    assert ledger["collection_retries"] == ledger["preparation_retries"] == 1


def test_recovery_expired_lease_consumes_budget_and_clamps_at_cutoff(
    lease_store, redis
):
    assert lease_store is not None
    first = _claim(lease_store)
    assert _claim(lease_store, now=first.expires_at) is None
    second = _claim(lease_store, now=CUTOFF - timedelta(seconds=5), retry_budget=2)
    assert second.expires_at == CUTOFF
    assert not lease_store.release_recovery(first)
    assert lease_store.release_recovery(second)
    assert _claim(lease_store, now=CUTOFF, retry_budget=3) is None


def test_recovery_lease_keeps_closed_delivery_and_invalid_inputs_read_only(
    lease_store, redis
):
    assert lease_store is not None
    from src.recovery_decision import Delivery, Preparation, RecoveryState

    missing = RecoveryState(False, False)
    for state in (
        replace(missing, delivery=Delivery.AMBIGUOUS),
        replace(missing, delivery=Delivery.DELIVERED, archive_pending=True),
        replace(missing, preparation=Preparation.READY),
    ):
        assert _claim(lease_store, state) is None
    for options, error in (
        ({"now": START.replace(tzinfo=None)}, "timezone"),
        ({"now": START + timedelta(days=1)}, "Chicago day"),
        ({"lease_for": timedelta(0)}, "lease duration"),
    ):
        with pytest.raises(ValueError, match=error):
            _claim(lease_store, **options)
    assert not redis

    lease = _claim(lease_store)
    (key,) = redis
    for malformed, error in (
        ("[]", "Invalid recovery ledger"),
        (
            json.dumps(dict(json.loads(lease.expected_record), collection_retries=-1)),
            "Invalid recovery ledger",
        ),
        (
            json.dumps(
                dict(
                    json.loads(lease.expected_record),
                    lease={"expires_at": "2026-12-15"},
                )
            ),
            "expiry",
        ),
        (
            json.dumps(
                dict(
                    json.loads(lease.expected_record),
                    lease={"expires_at": lease.expires_at.isoformat()},
                )
            ),
            "ownership",
        ),
    ):
        redis[key] = malformed
        with pytest.raises(ValueError, match=error):
            _claim(lease_store, retry_budget=2)
        assert redis[key] == malformed
