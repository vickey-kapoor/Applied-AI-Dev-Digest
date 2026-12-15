import importlib.util
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import pytest


RUN_AT = datetime(2026, 12, 15, 10, tzinfo=timezone.utc)
OBSERVED_AT = RUN_AT + timedelta(hours=1)


def runner():
    assert importlib.util.find_spec("src.collection_runner"), (
        "Collection runner is missing"
    )
    from src import collection_runner

    return collection_runner


class Redis:
    def __init__(self):
        self.values = {}
        self.conflict = None

    def get(self, key):
        return self.values.get(key)

    def put(self, key, value, ttl):
        assert ttl == 7 * 24 * 3600
        if key in self.values:
            return False
        self.values[key] = json.dumps(value)
        return True

    def cas(self, key, expected, value, ttl):
        if self.conflict:
            return self.conflict(key, value)
        assert ttl == 7 * 24 * 3600
        if self.values[key] != expected:
            return False
        self.values[key] = json.dumps(value)
        return True

    def patch(self, module):
        return patch.multiple(
            module,
            kv_get_raw=self.get,
            kv_set_if_absent=self.put,
            kv_compare_and_set=self.cas,
            _now=lambda: OBSERVED_AT,
        )


def test_partial_run_preserves_confirmed_observation_and_recovers_failed_source():
    module = runner()
    redis = Redis()
    adapters = {
        key: Mock(name=key) for key in ("success", "unreachable", "storage_error")
    }

    def collect(namespace, source, observed_at, adapter):
        assert namespace == "shadow" and observed_at >= OBSERVED_AT
        adapter("checkpoint-current")
        if source == "storage_error" and adapters[source].call_count == 1:
            raise OSError("Redis could not confirm")
        if source == "unreachable" and adapters[source].call_count == 1:
            return module.CollectionResult(source, observed_at, "fetch_failed")
        return module.CollectionResult(
            source, observed_at, "confirmed", (source + "-rev",), 1
        )

    with (
        redis.patch(module),
        patch.object(module, "collect_source", side_effect=collect),
    ):
        first = module.run_collection("shadow", "run", RUN_AT, adapters)
        with patch.object(
            module, "_now", return_value=OBSERVED_AT + timedelta(hours=6)
        ):
            # Simulate a late retry reusing the exact same lookback window.
            final = module.run_collection("shadow", "run", RUN_AT, adapters)

        assert module.read_run("production", "run") is None
        assert module.read_run("shadow", "run") == final
        with pytest.raises(ValueError, match="configuration differs"):
            module.run_collection(
                "shadow", "run", RUN_AT + timedelta(hours=1), adapters
            )

    assert first["observations"]["unreachable"]["status"] == "fetch_failed"
    assert first["observations"]["storage_error"]["status"] == "storage_failed"
    assert final["observations"]["success"] == first["observations"]["success"]
    assert final["observations"]["unreachable"]["revision_ids"] == ["unreachable-rev"]
    assert (
        final["observations"]["unreachable"]["observed_at"]
        == (OBSERVED_AT + timedelta(hours=6)).isoformat()
    )
    adapters["success"].assert_called_once_with(
        RUN_AT - timedelta(hours=72), "checkpoint-current"
    )
    assert adapters["unreachable"].call_args_list == [adapters["success"].call_args] * 2


def test_concurrent_confirmed_observation_cannot_be_overwritten():
    module = runner()
    redis = Redis()
    losing = module.CollectionResult("feed", OBSERVED_AT, "superseded")
    winner = {
        "status": "confirmed",
        "observed_at": RUN_AT.isoformat(),
        "revision_ids": ["winner"],
    }

    def conflict(key, value):
        value["observations"]["feed"] = winner
        redis.values[key] = json.dumps(value)
        redis.conflict = None
        return False

    redis.conflict = conflict
    with (
        redis.patch(module),
        patch.object(module, "collect_source", return_value=losing),
    ):
        saved = module.run_collection("shadow", "race", RUN_AT, {"feed": Mock()})
    assert saved["observations"]["feed"] == winner


def test_unconfirmed_manifest_write_fails_visibly():
    module = runner()
    redis = Redis()
    redis.conflict = lambda *_: False
    result = module.CollectionResult("feed", OBSERVED_AT, "confirmed", ("revision",))
    with (
        redis.patch(module),
        patch.object(module, "collect_source", return_value=result),
    ):
        with pytest.raises(RuntimeError, match="every write attempt"):
            module.run_collection("shadow", "stalled", RUN_AT, {"feed": Mock()})
        assert module.read_run("shadow", "stalled")["observations"] == {}
        with pytest.raises(ValueError, match="timezone"):
            module.run_collection("shadow", "invalid", RUN_AT.replace(tzinfo=None), {})
