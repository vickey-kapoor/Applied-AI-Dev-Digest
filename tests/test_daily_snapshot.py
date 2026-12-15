import importlib.util
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

CUTOFF = datetime(2026, 12, 15, 11, tzinfo=timezone.utc)


@pytest.fixture
def setup_store(monkeypatch):
    if importlib.util.find_spec("src.daily_snapshot") is None:
        return None
    from src import collection_store, daily_snapshot

    records = {}

    def store(key, value, ttl):
        assert ttl > 0
        if key in records:
            return False
        records[key] = json.dumps(value)
        return True

    def compare_and_set(key, expected, value, ttl):
        if records.get(key) != expected:
            return False
        del records[key]
        return store(key, value, ttl)

    for module in (collection_store, daily_snapshot):
        monkeypatch.setattr(module, "kv_get_raw", records.get)
        monkeypatch.setattr(module, "kv_set_if_absent", store)
    monkeypatch.setattr(collection_store, "kv_compare_and_set", compare_and_set)

    def add(name, published):
        candidate = collection_store.Candidate(
            name, "https://example.org", published, "direct", "evidence"
        )
        return collection_store.save_collection(
            "shadow", name, None, CUTOFF, name, [candidate]
        )[0]

    return daily_snapshot, collection_store, records, add


def test_freeze_respects_cutoff_and_reuses_existing_snapshot(setup_store):
    assert setup_store is not None, "Daily snapshot has not been implemented"
    snapshots, _, _, add = setup_store
    keep = add("keep", CUTOFF - timedelta(hours=72))
    late = add("late", CUTOFF)
    old = add("old", CUTOFF - timedelta(hours=73))
    future = add("future", CUTOFF + timedelta(seconds=1))
    observed = dict.fromkeys([keep, old, future], CUTOFF)
    observed[late] = CUTOFF + timedelta(seconds=1)
    saved = snapshots.freeze_snapshot(
        "shadow", CUTOFF, observed, {"feed": "partial"}, "v1"
    )
    assert saved["inputs"]["revisions"] == [keep]
    assert saved["inputs"]["coverage"] == {"feed": "partial"}
    assert saved["inputs"]["policy_version"] == "v1"
    replayed = snapshots.freeze_snapshot(
        "shadow", CUTOFF + timedelta(hours=1), {}, {}, "v2"
    )
    assert replayed == saved
    assert snapshots.read_snapshot("production", CUTOFF.date()) is None


def test_snapshot_errors_on_missing_or_corrupt_evidence(setup_store):
    assert setup_store is not None, "Daily snapshot has not been implemented"
    snapshots, collection, records, add = setup_store
    revision = add("paper", CUTOFF)
    record_key = next(key for key in records if key.endswith(revision))
    with patch.object(collection, "kv_compare_and_set", return_value=False):
        with pytest.raises(RuntimeError, match="retained"):
            snapshots.freeze_snapshot("shadow", CUTOFF, {revision: CUTOFF}, {}, "v1")
    assert snapshots.read_snapshot("shadow", CUTOFF.date()) is None

    snapshots.freeze_snapshot("shadow", CUTOFF, {revision: CUTOFF}, {}, "v1")
    del records[record_key]
    with pytest.raises(ValueError, match="revision missing"):
        snapshots.read_snapshot("shadow", CUTOFF.date())
    key = next(key for key in records if ":snapshot:" in key)
    snapshot = json.loads(records[key])
    snapshot["inputs"]["revisions"] = []
    records[key] = json.dumps(snapshot)
    with pytest.raises(ValueError, match="inconsistent"):
        snapshots.read_snapshot("shadow", CUTOFF.date())


def test_snapshot_uses_first_writer_and_chicago_date(setup_store):
    assert setup_store is not None, "Daily snapshot has not been implemented"
    snapshots, _, _, _ = setup_store
    cutoff = datetime(2026, 12, 15, 5, tzinfo=timezone.utc)
    real_set = snapshots.kv_set_if_absent

    def competing_writer(key, value, ttl):
        with patch.object(snapshots, "kv_set_if_absent", real_set):
            winner = snapshots.freeze_snapshot("shadow", cutoff, {}, {}, "first")
        assert winner["inputs"]["policy_version"] == "first"
        return real_set(key, value, ttl)

    with patch.object(snapshots, "kv_set_if_absent", competing_writer):
        saved = snapshots.freeze_snapshot("shadow", cutoff, {}, {}, "second")
    assert saved["inputs"]["policy_version"] == "first"
    assert saved["day"] == "2026-12-14"

    with patch.object(snapshots, "kv_set_if_absent", return_value=False):
        with pytest.raises(RuntimeError, match="Concurrent daily snapshot missing"):
            snapshots.freeze_snapshot("production", cutoff, {}, {}, "v1")
