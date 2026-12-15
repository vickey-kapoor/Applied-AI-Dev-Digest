import importlib.util
import json
from unittest.mock import patch

import pytest


def rehearsal():
    assert importlib.util.find_spec("src.shadow_rehearsal"), (
        "Shadow rehearsal is missing"
    )
    from src import shadow_rehearsal

    return shadow_rehearsal


@pytest.mark.parametrize(
    ("scenario", "status", "reason", "refusal", "calls"),
    [
        ("ready", "ready", "verified", None, 2),
        ("quiet", "skipped", "empty_collection", "not_ready", 0),
        ("outage", "failed", "empty_collection", "not_ready", 0),
        ("previously-delivered", "skipped", "previously_delivered", "not_ready", 0),
    ],
)
def test_offline_shadow_rehearsal(scenario, status, reason, refusal, calls):
    module = rehearsal()
    with patch.object(
        module.kv_client,
        "_get_config",
        side_effect=AssertionError("Redis credentials read"),
    ) as credentials:
        first = module.run_rehearsal(scenario)
        second = module.run_rehearsal(scenario)
    credentials.assert_not_called()
    assert first == second
    assert (
        first["preparation"],
        first["reason"],
        first["delivery_refusal"],
        first["mock_model_calls"],
    ) == (status, reason, refusal, calls)


def test_offline_shadow_cli_json_and_wrong_scenario(capsys):
    module = rehearsal()
    with pytest.raises(ValueError, match="Unknown rehearsal scenario"):
        module.run_rehearsal("live")
    with patch("sys.argv", ["shadow-rehearsal"]):
        module.main()
    report = json.loads(capsys.readouterr().out)
    assert sorted(report) == ["outage", "previously-delivered", "quiet", "ready"]
    assert report["ready"]["candidates"] == 1


def test_offline_shadow_rejects_transport_attempt():
    module = rehearsal()

    def attempted_connection():
        module.socket.getaddrinfo("example.org", 443)

    with patch.object(
        module.collect_digest,
        "run_collection",
        side_effect=lambda *_: attempted_connection(),
    ):
        with pytest.raises(RuntimeError, match="Network access is disabled"):
            module.run_rehearsal("ready")


def test_rehearsal_transport_rejects_unmodeled_redis_operations():
    module = rehearsal()
    redis = module._MemoryRedis()
    with pytest.raises(AssertionError, match="Unexpected Redis request"):
        redis.request("GET", "/unexpected", [])
    with pytest.raises(AssertionError, match="Unexpected Redis command"):
        redis.request("POST", "/", ["DEL", "key"])
    assert redis.request("POST", "/", ["SET", "key", "value", "NX"]) == {"result": "OK"}
    assert redis.request("POST", "/", ["SET", "key", "changed", "NX"]) == {
        "result": None
    }
    command = [
        "EVAL",
        module.kv_client._LUA_COMPARE_AND_SET,
        "1",
        "key",
        "wrong",
        "new",
        "10",
    ]
    assert redis.request("POST", "/", command) == {"result": None}
    assert redis.request("POST", "/", ["GET", "key"]) == {"result": "value"}


def test_rehearsal_rejects_missing_preparation_and_changed_fixture_outcome():
    module = rehearsal()
    with patch.object(module, "read_preparation", return_value=None):
        with pytest.raises(RuntimeError, match="saved fixture preparation"):
            module.run_rehearsal("ready")
    with patch.object(module, "_run", return_value={"preparation": "wrong"}):
        with pytest.raises(RuntimeError, match="Unexpected ready rehearsal outcome"):
            module.run_rehearsal("ready")


def test_rehearsal_detects_transport_attempt_even_if_a_stage_catches_it():
    module = rehearsal()
    actual_prepare = module.run_preparation

    def try_network(*args, **kwargs):
        try:
            module.socket.getaddrinfo("example.org", 443)
        except RuntimeError:
            return actual_prepare(*args, **kwargs)

    with patch.object(module, "run_preparation", side_effect=try_network):
        with pytest.raises(RuntimeError, match="attempted network access"):
            module.run_rehearsal("ready")
