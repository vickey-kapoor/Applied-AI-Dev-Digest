import importlib.util
import json
import os
from datetime import datetime, timezone
from subprocess import CompletedProcess
from unittest.mock import patch

import pytest


SUMMER = "0 1,5,9,13,17,21 * * *"
WINTER = "0 2,6,10,14,18,22 * * *"


def shadow():
    assert importlib.util.find_spec("src.shadow_collection"), (
        "Shadow collection is missing"
    )
    from src import shadow_collection

    return shadow_collection


def utc(value):
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)


def test_scheduled_shadow_slot_uses_the_nominal_chicago_instant():
    module = shadow()
    slot = module.scheduled_shadow_slot
    assert slot(utc("2026-07-02T05:38:00"), SUMMER) == utc("2026-07-02T05:00:00")
    assert slot(utc("2026-07-02T06:00:00"), WINTER) is None
    assert slot(utc("2026-12-02T06:49:00"), WINTER) == utc("2026-12-02T06:00:00")
    assert slot(utc("2026-12-02T05:00:00"), SUMMER) is None
    assert slot(utc("2026-12-02T08:01:00"), WINTER) is None
    # Midnight CST and the first 04:00 CDT slot are three absolute hours apart.
    assert slot(utc("2026-03-08T06:01:00"), WINTER) == utc("2026-03-08T06:00:00")
    assert slot(utc("2026-03-08T09:01:00"), SUMMER) == utc("2026-03-08T09:00:00")
    # Midnight CDT and the first 04:00 CST slot are five absolute hours apart.
    assert slot(utc("2026-11-01T05:01:00"), SUMMER) == utc("2026-11-01T05:00:00")
    assert slot(utc("2026-11-01T10:01:00"), WINTER) == utc("2026-11-01T10:00:00")
    with pytest.raises(ValueError, match="timezone"):
        slot(datetime(2026, 12, 2, 6), WINTER)
    with pytest.raises(ValueError, match="Unexpected"):
        slot(utc("2026-12-02T06:00:00"), "* * * * *")


def test_shadow_collection_is_disabled_by_default_and_requires_isolated_credentials(
    capsys,
):
    module = shadow()
    with (
        patch.dict(os.environ, {"KV_REST_API_TOKEN": "live-token"}, clear=True),
        patch(
            "sys.argv",
            ["shadow", "--created-at", "2026-12-02T06:03:00Z", "--schedule", WINTER],
        ),
        patch.object(module.subprocess, "run") as child,
    ):
        assert module.main() == 0
        assert json.loads(capsys.readouterr().out) == {"status": "disabled"}
        os.environ["SHADOW_COLLECTION_ENABLED"] = "true"
        assert module.main(clock=lambda: utc("2026-12-02T06:05:00")) == 1
        assert json.loads(capsys.readouterr().out) == {
            "status": "failed",
            "reason": "shadow_collection_unavailable",
        }
        child.assert_not_called()


def test_shadow_collection_passes_only_shadow_environment_and_reuses_run_time(capsys):
    module = shadow()
    environment = {
        "SHADOW_COLLECTION_ENABLED": "true",
        "SHADOW_KV_REST_API_URL": "https://shadow-redis.example.org",
        "SHADOW_KV_REST_API_TOKEN": "fixture-shadow-token",
        "TELEGRAM_BOT_TOKEN": "live-sender-token",
        "OPENAI_API_KEY": "live-model-token",
        "KV_REST_API_URL": "https://live-redis.example.org",
        "KV_REST_API_TOKEN": "live-redis-token",
        "PATH": "/usr/bin",
    }
    with (
        patch.dict(os.environ, environment, clear=True),
        patch(
            "sys.argv",
            ["shadow", "--created-at", "2026-12-02T06:03:00Z", "--schedule", WINTER],
        ),
        patch.object(
            module.subprocess,
            "run",
            return_value=CompletedProcess(
                [], 1, '{"status": "incomplete"}', "fixture raw diagnostics"
            ),
        ) as child,
    ):
        assert module.main(clock=lambda: utc("2026-12-02T06:04:00")) == 1
        # The same inferred slot is usable through the deadline.
        assert module.main(clock=lambda: utc("2026-12-02T08:00:00")) == 1
    captured = capsys.readouterr()
    assert captured.err == ""
    assert [json.loads(line) for line in captured.out.splitlines()] == [
        {"status": "incomplete"},
        {"status": "incomplete"},
    ]
    assert child.call_args_list[0] == child.call_args_list[1]
    args = child.call_args.args[0]
    assert args[1:3] == ["-m", "src.collect_digest"]
    assert args[3:] == [
        "--namespace",
        "digest-shadow-v1",
        "--scheduled-for",
        "2026-12-02T06:00:00+00:00",
    ]
    assert child.call_args.kwargs["env"] == {
        "PATH": "/usr/bin",
        "KV_REST_API_URL": "https://shadow-redis.example.org",
        "KV_REST_API_TOKEN": "fixture-shadow-token",
    }


def test_shadow_collection_does_not_call_redis_on_the_other_utc_trigger(capsys):
    module = shadow()
    with (
        patch.dict(os.environ, {"SHADOW_COLLECTION_ENABLED": "true"}, clear=True),
        patch(
            "sys.argv",
            ["shadow", "--created-at", "2026-07-02T06:01:00Z", "--schedule", WINTER],
        ),
        patch.object(module.subprocess, "run") as child,
    ):
        assert module.main() == 0
    assert json.loads(capsys.readouterr().out) == {"status": "not_expected_slot"}
    child.assert_not_called()


def test_shadow_collection_redacts_invalid_child_output(capsys):
    module = shadow()
    with (
        patch.object(module, "_shadow_environment", return_value={}),
        patch.dict(os.environ, {"SHADOW_COLLECTION_ENABLED": "true"}, clear=True),
        patch(
            "sys.argv",
            ["shadow", "--created-at", "2026-12-02T06:01:00Z", "--schedule", WINTER],
        ),
        patch.object(
            module.subprocess,
            "run",
            return_value=CompletedProcess([], 1, "[]", "opaque error"),
        ),
    ):
        assert module.main(clock=lambda: utc("2026-12-02T06:02:00")) == 1
    assert json.loads(capsys.readouterr().out) == {
        "status": "failed",
        "reason": "shadow_collection_unavailable",
    }


@pytest.mark.parametrize("runtime", ["2026-12-02T08:00:01", "2026-12-15T08:00:00"])
def test_shadow_collection_cannot_run_an_expired_slot_on_retry(capsys, runtime):
    module = shadow()
    with (
        patch.object(module, "_now", return_value=utc(runtime), create=True),
        patch.dict(os.environ, {"SHADOW_COLLECTION_ENABLED": "true"}, clear=True),
        patch(
            "sys.argv",
            ["shadow", "--created-at", "2026-12-02T06:03:00Z", "--schedule", WINTER],
        ),
        patch.object(module, "_shadow_environment", return_value={}) as credentials,
        patch.object(
            module.subprocess,
            "run",
            return_value=CompletedProcess([], 0, '{"status": "confirmed"}', ""),
        ) as child,
    ):
        assert module.main() == 1
    credentials.assert_not_called()
    child.assert_not_called()
    assert json.loads(capsys.readouterr().out) == {"status": "stale_slot"}


def test_shadow_collection_refuses_an_unzoned_runtime_clock():
    module = shadow()
    with (
        patch.dict(os.environ, {"SHADOW_COLLECTION_ENABLED": "true"}, clear=True),
        patch(
            "sys.argv",
            ["shadow", "--created-at", "2026-12-02T06:01:00Z", "--schedule", WINTER],
        ),
        patch.object(module, "_shadow_environment") as credentials,
        patch.object(module.subprocess, "run") as child,
    ):
        assert module.main(clock=lambda: datetime(2026, 12, 2, 6, 1)) == 1
    credentials.assert_not_called()
    child.assert_not_called()
