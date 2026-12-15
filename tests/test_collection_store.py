import importlib.util
import json
from datetime import datetime, timezone
from unittest.mock import patch

import pytest


@pytest.fixture
def collection_store():
    # The comparison runner also executes this file on the pre-feature base.
    if importlib.util.find_spec("src.collection_store") is None:
        return None
    from src import collection_store

    return collection_store


@pytest.fixture
def redis(collection_store):
    records = {}

    def put(key, value, ttl):
        assert ttl > 0
        if key in records:
            return False
        records[key] = json.dumps(value)
        return True

    def cas(key, expected, value, ttl):
        if records.get(key) != expected:
            return False
        del records[key]
        return put(key, value, ttl)

    if collection_store is None:
        yield records
        return

    with (
        patch.object(collection_store, "kv_get_raw", side_effect=records.get),
        patch.object(collection_store, "kv_set_if_absent", side_effect=put),
        patch.object(collection_store, "kv_compare_and_set", side_effect=cas),
    ):
        yield records


NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)


def test_collection_replay_and_namespace(collection_store, redis):
    assert collection_store is not None, "Collection storage has not been implemented"
    store = collection_store
    candidate = store.Candidate(
        "paper:1", "https://example.org/paper", NOW, "direct", "é" * 7000
    )
    saved = store.save_collection(
        "shadow", "feed", None, NOW, "v1", [candidate, candidate]
    )
    checkpoint = store.read_checkpoint("shadow", "feed")
    assert len(saved) == 1
    assert json.loads(checkpoint)["cursor"] == "v1"
    record = store.read_revision("shadow", saved[0])
    with pytest.raises(ValueError, match="missing"):
        store.read_revision("production", saved[0])
    assert record["truncated"] is True and len(record["evidence"].encode()) == 12 * 1024
    assert (
        store.save_collection("shadow", "feed", checkpoint, NOW, "v2", [candidate])
        == saved
    )
    assert store.save_collection("shadow", "feed", checkpoint, NOW, "stale", []) is None
    assert json.loads(store.read_checkpoint("shadow", "feed"))["cursor"] == "v2"
    assert store.read_checkpoint("production", "feed") is None


def test_collection_write_failure_does_not_advance(collection_store, redis):
    assert collection_store is not None, "Collection storage has not been implemented"
    store = collection_store
    assert store.save_collection("shadow", "feed", None, NOW, "safe", []) == []
    checkpoint = store.read_checkpoint("shadow", "feed")
    item = store.Candidate("id", "https://example.org", NOW, "direct", "evidence")
    with patch.object(store, "kv_set_if_absent", side_effect=OSError):
        with pytest.raises(OSError):
            store.save_collection("shadow", "feed", checkpoint, NOW, "unsafe", [item])
    assert store.read_checkpoint("shadow", "feed") == checkpoint


def test_collection_rejects_naive_timestamps_and_corrupt_revisions(
    collection_store, redis
):
    assert collection_store is not None, "Collection storage has not been implemented"
    store = collection_store
    with pytest.raises(ValueError, match="timezone"):
        store.save_collection(
            "shadow", "feed", None, NOW.replace(tzinfo=None), None, []
        )
    item = store.Candidate("id", "https://example.org", NOW, "direct", "evidence")
    saved = store.save_collection("shadow", "feed", None, NOW, "first", [item])
    checkpoint = store.read_checkpoint("shadow", "feed")
    key = next(key for key in redis if ":revision:" in key)
    redis[key] = "{}"
    with pytest.raises(ValueError, match="inconsistent"):
        store.read_revision("shadow", saved[0])
    with pytest.raises(ValueError, match="inconsistent"):
        store.save_collection("shadow", "feed", checkpoint, NOW, "second", [item])
    assert store.read_checkpoint("shadow", "feed") == checkpoint

    redis[key] = json.dumps(item.record())
    with patch.object(store, "kv_compare_and_set", return_value=False):
        with pytest.raises(RuntimeError, match="changed during replay"):
            store.save_collection("shadow", "feed", checkpoint, NOW, "second", [item])
