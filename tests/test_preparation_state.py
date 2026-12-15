import importlib.util
import json
from datetime import datetime, timedelta, timezone

import pytest

NOW = datetime(2026, 12, 15, 11, tzinfo=timezone.utc)
DAY = NOW.date()
LEASE_DURATION = timedelta(minutes=15)


@pytest.fixture
def storage(monkeypatch):
    if importlib.util.find_spec("src.preparation_state") is None:
        return None
    from src import preparation_state

    records = {}
    snapshots = {
        "shadow": {"id": "snapshot-a", "inputs": {"revisions": ["evidence-a"]}}
    }

    def set_absent(key, value, ttl):
        assert ttl == 14 * 24 * 60 * 60
        if key in records:
            return False
        records[key] = json.dumps(value)
        return True

    def compare_and_set(key, expected, value, ttl):
        assert ttl == 14 * 24 * 60 * 60
        if records.get(key) != expected:
            return False
        records[key] = json.dumps(value)
        return True

    monkeypatch.setattr(preparation_state, "kv_get_raw", records.get)
    monkeypatch.setattr(preparation_state, "kv_set_if_absent", set_absent)
    monkeypatch.setattr(preparation_state, "kv_compare_and_set", compare_and_set)
    monkeypatch.setattr(
        preparation_state,
        "read_snapshot",
        lambda namespace, day: snapshots.get(namespace),
    )
    return preparation_state, records, snapshots


def test_preparation_writes_exact_ready_payload_atomically(storage):
    assert storage is not None, "Preparation state has not been implemented"
    preparation, records, _ = storage
    lease = preparation.acquire_preparation("shadow", DAY, NOW, LEASE_DURATION)
    assert preparation.acquire_preparation("shadow", DAY, NOW, LEASE_DURATION) is None
    payload = "**Brief** with exact whitespace\n"
    with pytest.raises(ValueError, match="outside"):
        preparation.publish_ready(
            lease,
            NOW,
            verified_payload=payload,
            evidence_revision="late",
            verifier_version="v1",
        )
    with pytest.raises(ValueError, match="required"):
        preparation.publish_ready(
            lease,
            NOW,
            verified_payload="  ",
            evidence_revision="evidence-a",
            verifier_version="v1",
        )
    assert preparation.publish_ready(
        lease,
        NOW,
        verified_payload=payload,
        evidence_revision="evidence-a",
        verifier_version="v1",
    )
    state = preparation.read_preparation("shadow", DAY)
    assert state["status"] == "ready"
    assert state["version"] == 2
    assert state["attempts"] == 1
    assert state["payload"] == payload
    assert state["evidence_revision"] == "evidence-a"
    assert state["snapshot_id"] == "snapshot-a"
    assert preparation.acquire_preparation("shadow", DAY, NOW, LEASE_DURATION) is None
    assert not preparation.record_skip(lease, NOW, reason="stale claim")
    state["payload"] += "changed"
    records[lease.key] = json.dumps(state)
    with pytest.raises(ValueError, match="hash mismatch"):
        preparation.read_preparation("shadow", DAY)


def test_retry_reuses_snapshot_and_skip_is_terminal(storage):
    assert storage is not None, "Preparation state has not been implemented"
    preparation, _, snapshots = storage
    lease = preparation.acquire_preparation("shadow", DAY, NOW, LEASE_DURATION)
    with pytest.raises(ValueError, match="failure reason"):
        preparation.record_failure(lease, NOW, reason="")
    assert preparation.record_failure(lease, NOW, reason="model unavailable")
    assert preparation.read_preparation("shadow", DAY)["status"] == "failed"
    snapshots["shadow"]["id"] = "replacement"
    with pytest.raises(ValueError, match="snapshot changed"):
        preparation.acquire_preparation("shadow", DAY, NOW, LEASE_DURATION)
    snapshots["shadow"]["id"] = "snapshot-a"
    replacement = preparation.acquire_preparation("shadow", DAY, NOW, LEASE_DURATION)
    with pytest.raises(ValueError, match="skip reason"):
        preparation.record_skip(replacement, NOW, reason=" ")
    assert preparation.record_skip(replacement, NOW, reason="no eligible candidates")
    assert preparation.read_preparation("shadow", DAY)["version"] == 4
    assert preparation.read_preparation("shadow", DAY)["attempts"] == 2
    assert preparation.acquire_preparation("shadow", DAY, NOW, LEASE_DURATION) is None
    assert preparation.read_preparation("production", DAY) is None


def test_expired_leases_and_losing_writers_cannot_finalize(storage, monkeypatch):
    assert storage is not None, "Preparation state has not been implemented"
    preparation, records, _ = storage
    original_set = preparation.kv_set_if_absent
    monkeypatch.setattr(preparation, "kv_set_if_absent", lambda *args: False)
    assert preparation.acquire_preparation("shadow", DAY, NOW, LEASE_DURATION) is None
    monkeypatch.setattr(preparation, "kv_set_if_absent", original_set)
    initial = preparation.acquire_preparation("shadow", DAY, NOW, LEASE_DURATION)
    expired = NOW + LEASE_DURATION
    assert not preparation.record_failure(initial, expired, reason="too late")
    replacement = preparation.acquire_preparation(
        "shadow", DAY, expired, LEASE_DURATION
    )
    assert replacement != initial
    assert not preparation.record_failure(initial, NOW, reason="old owner")
    assert preparation.record_skip(replacement, expired, reason="healthy quiet day")

    records[initial.key] = "{}"
    with pytest.raises(ValueError, match="inconsistent"):
        preparation.read_preparation("shadow", DAY)


def test_acquisition_requires_a_snapshot_and_valid_lease(storage):
    assert storage is not None, "Preparation state has not been implemented"
    preparation, _, _ = storage
    with pytest.raises(ValueError, match="snapshot missing"):
        preparation.acquire_preparation("production", DAY, NOW, LEASE_DURATION)
    with pytest.raises(ValueError, match="lease duration"):
        preparation.acquire_preparation("shadow", DAY, NOW, timedelta(0))
    with pytest.raises(ValueError, match="timezone"):
        preparation.acquire_preparation(
            "shadow", DAY, NOW.replace(tzinfo=None), LEASE_DURATION
        )
