"""Archive repair works with any switch value and has no way to send."""

import importlib.util
import json
from unittest.mock import Mock

import pytest
import requests

from tests.morning_support import World, telegram_reply

REJECTED = {"ok": False, "error_code": 400, "description": "Bad Request"}


@pytest.fixture
def world(monkeypatch, tmp_path):
    assert importlib.util.find_spec("src.morning"), "The morning path is required"
    return World(monkeypatch, tmp_path)


def forbidden(*_, **__):
    raise AssertionError("Archive repair reached a service it must not use")


def forbid_sending(world, monkeypatch):
    """Fail on every layer that could lead to a request or a new claim."""
    from src import (
        digest_claim,
        fenced_delivery,
        kv_client,
        morning,
        morning_deliver,
        prepared_delivery,
    )

    world.post.reset_mock()
    world.post.side_effect = forbidden
    monkeypatch.setattr(morning, "send_telegram_message", forbidden)
    monkeypatch.setattr(morning_deliver, "deliver_with_intent", forbidden)
    monkeypatch.setattr(fenced_delivery, "deliver_prepared", forbidden)
    monkeypatch.setattr(prepared_delivery, "acquire_sending_claim", forbidden)
    monkeypatch.setattr(digest_claim, "acquire_sending_claim", forbidden)
    request, violations = world.redis.request, []

    def guarded(method, path, command):
        if command[0] != "GET":
            keys = " ".join(map(str, command[1:4]))
            # Repair may close an existing intent, but never open a new one.
            if "digest:claim:" in keys or (
                command[0] == "SET" and "delivery:intent:" in keys
            ):
                violations.append(keys)
        return request(method, path, command)

    monkeypatch.setattr(kv_client, "_kv_request", guarded)
    return violations


@pytest.mark.parametrize("switch", [None, "", "legacy", "typo", "morning"])
def test_unfinished_archive_work_is_repaired_for_any_switch(world, monkeypatch, switch):
    from src import morning_archive
    from src.morning import NAMESPACE, healthy
    from src.pending_archive import pending_archive_events

    world.ready()
    with monkeypatch.context() as patch:
        patch.setattr(
            morning_archive.archive_batch, "replay_day", Mock(side_effect=OSError)
        )
        assert world.run("deliver")["archive_settled"] is False
    violations = forbid_sending(world, monkeypatch)
    world.switch = switch
    report = world.at(12).run("archive")
    assert report["status"] == "archived" and healthy(report)
    assert not pending_archive_events(NAMESPACE, world.day)
    assert json.loads(world.archived())["digests"][0]["telegram_sent"] is True
    world.post.assert_not_called()
    assert not violations


@pytest.mark.parametrize("case", ["unsent", "rejected", "uncertain", "interrupted"])
def test_repair_inside_the_window_never_sends_or_claims(world, monkeypatch, case):
    world.ready()
    if case == "rejected":
        world.post.side_effect = lambda *_, **__: telegram_reply(400, REJECTED)
        world.run("deliver")
    elif case == "uncertain":
        world.post.side_effect = requests.ReadTimeout("late")
        world.run("deliver")
    elif case == "interrupted":
        world.post.side_effect = SystemExit
        with pytest.raises(SystemExit):
            world.run("deliver")
    claim = world.redis.claim(world.day)
    violations = forbid_sending(world, monkeypatch)
    world.switch = "legacy"
    assert world.at(7, 45).run("archive")["status"] == (
        "archive_unsettled" if case == "interrupted" else "archived"
    )
    assert world.redis.claim(world.day) == claim
    world.post.assert_not_called()
    assert not violations


def test_repair_receives_no_sending_model_or_fetching_factory(world, monkeypatch):
    from src import morning

    received = []

    def capture(runtime):
        received.append(runtime)
        return {"status": "archived"}

    monkeypatch.setitem(morning.STAGES, "archive", capture)
    world.run("archive")
    (runtime,) = received
    for factory in (runtime.transport, runtime.model_client, runtime.sources):
        with pytest.raises(RuntimeError, match="Archive repair"):
            factory()


def test_repair_runs_without_sending_or_model_credentials(world, monkeypatch, capsys):
    from src import morning

    world.assessment.update(exclusion="routine-bump")
    world.at(4, 30).run("collect")
    world.at(5).run("prepare")
    monkeypatch.setattr(morning, "DigestArchive", lambda _: world.archive)
    monkeypatch.setattr(morning.Runtime, "now", lambda _: world.at(12).utc())
    env = {
        "GITHUB_REPOSITORY": morning.REPOSITORY,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_RUN_ID": "7",
    }
    assert morning.main(["archive"], env) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "archived"
    assert json.loads(world.archived())["digests"][0]["delivery_status"] == "skipped"
    # The switch exemption does not extend to untrusted runs or other stages.
    assert morning.main(["archive"], {}) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "untrusted_invocation"
    assert morning.main(["deliver"], env) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "sender_inactive"
