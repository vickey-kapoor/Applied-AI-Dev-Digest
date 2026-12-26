"""Only proven non-delivery allows one more attempt on the same morning."""

import importlib.util
import json
from unittest.mock import Mock

import pytest
import requests

from tests.memory_redis import writes
from tests.morning_support import World, telegram_reply

REJECTED = {"ok": False, "error_code": 400, "description": "Bad Request"}


@pytest.fixture
def world(monkeypatch, tmp_path):
    assert importlib.util.find_spec("src.morning"), "The morning path is required"
    return World(monkeypatch, tmp_path).ready()


def reply_once(world, first):
    replies = iter([first])

    def post(*_, **__):
        value = next(replies, None)
        if isinstance(value, Exception):
            raise value
        return telegram_reply() if value is None else value

    world.post.side_effect = post


def test_definite_rejection_allows_the_backup_to_send(world):
    from src.morning import NAMESPACE, healthy
    from src.delivery_intent import read_delivery_intent

    reply_once(world, telegram_reply(400, REJECTED))
    first = world.run("deliver")
    assert first["status"] == "proven_non_delivery" and not healthy(first)
    rejected, _ = read_delivery_intent(NAMESPACE, world.day)

    assert world.at(7, 45).run("deliver")["status"] == "delivered"
    assert world.post.call_count == 2
    sent, proof = read_delivery_intent(NAMESPACE, world.day)
    assert sent.attempt_id != rejected.attempt_id
    assert proof.outcome.value == "delivered"
    audit = [json.loads(x) for x in world.archived("delivery_audit.jsonl").splitlines()]
    assert [(row["attempt_id"], row["event_type"]) for row in audit] == [
        (rejected.attempt_id, "claimed"),
        (rejected.attempt_id, "proven_non_delivery"),
        (sent.attempt_id, "claimed"),
        (sent.attempt_id, "delivered"),
    ]
    assert world.at(7, 50).run("deliver")["status"] == "already_delivered"
    assert world.post.call_count == 2


def test_retry_works_before_the_rejection_reaches_git(world, monkeypatch):
    from src import morning_archive

    reply_once(world, telegram_reply(400, REJECTED))
    with monkeypatch.context() as patch:
        patch.setattr(
            morning_archive, "replay_delivery_audit", Mock(side_effect=OSError)
        )
        assert world.run("deliver")["archive_settled"] is False
    report = world.at(7, 45).run("deliver")
    assert report["status"] == "delivered" and report["archive_settled"] is True
    assert len(world.archived("delivery_audit.jsonl").splitlines()) == 4


def test_two_rejections_exhaust_the_daily_limit(world):
    world.post.side_effect = lambda *_, **__: telegram_reply(400, REJECTED)
    for minute in (30, 45, 50):
        assert world.at(7, minute).run("deliver")["status"] == "proven_non_delivery"
    assert world.post.call_count == 2


def test_retry_still_respects_the_window(world):
    reply_once(world, telegram_reply(400, REJECTED))
    world.run("deliver")
    world.at(8).run("deliver")
    assert world.post.call_count == 1


@pytest.mark.parametrize(
    "uncertain",
    [
        requests.ReadTimeout("late"),
        requests.ConnectionError("reset"),
        telegram_reply(302, {}),
        telegram_reply(500, {"ok": False, "error_code": 500}),
        telegram_reply(200, ["malformed"]),
        telegram_reply(200, {"ok": True}),
        telegram_reply(400, {"ok": True, "result": {"message_id": 1}}),
        telegram_reply(400, {"ok": False, "error_code": 403}),
        telegram_reply(400, {**REJECTED, "result": {"message_id": 1}}),
    ],
    ids=[
        "timeout",
        "reset",
        "redirect",
        "server-error",
        "malformed",
        "incomplete",
        "contradictory",
        "mismatched-code",
        "rejection-with-receipt",
    ],
)
def test_uncertain_reply_stays_locked(world, uncertain):
    """Supported control: these replies never allowed a second request."""
    reply_once(world, uncertain)
    assert world.run("deliver")["status"] == "ambiguous_delivery"
    assert world.at(7, 45).run("deliver")["status"] == "ambiguous_delivery"
    # Losing the claim must not turn an uncertain send into a new one.
    del world.redis.values[f"digest:claim:{world.day}"]
    world.at(7, 50).run("deliver")
    world.post.assert_called_once()


def test_unrecorded_rejection_stays_locked(world):
    """Without durable proof, the backup cannot tell that nothing arrived."""
    reply_once(world, telegram_reply(400, REJECTED))
    queue = writes("archive:reconcile:")
    world.redis.fail = lambda c: queue(c) and "proven_non_delivery" in str(c)
    world.run("deliver")
    world.redis.fail = lambda _: False
    assert world.at(7, 45).run("deliver")["status"] == "held"
    world.post.assert_called_once()


def test_backup_during_the_primary_request_never_sends(world):
    backups = []

    def post(*_, **__):
        if not backups:
            backups.append(None)
            backups[0] = world.at(7, 45).run("deliver")["status"]
            return telegram_reply(400, REJECTED)
        return telegram_reply()

    world.post.side_effect = post
    assert world.run("deliver")["status"] == "proven_non_delivery"
    assert backups == ["held"] and world.post.call_count == 1
    assert world.at(7, 50).run("deliver")["status"] == "delivered"
    assert world.post.call_count == 2


@pytest.mark.parametrize("point", ["archive:reconcile:", "digest:claim:"])
def test_backup_racing_the_release_sends_at_most_once(world, point):
    """Start a backup right after the proof is queued or the claim released."""
    reply_once(world, telegram_reply(400, REJECTED))
    original, state = world.redis.request, {"backup": None}

    def request(method, path, command):
        result = original(method, path, command)
        rejected = world.post.called and (
            "proven_non_delivery" in str(command)
            or "pre_delivery_failed" in str(command)
        )
        if state["backup"] is None and rejected and writes(point)(command):
            state["backup"] = "running"
            state["backup"] = world.at(7, 45).run("deliver")["status"]
        return result

    from src import kv_client

    kv_client._kv_request = request
    world.run("deliver")
    assert state["backup"] in {"held", "delivered", "proven_non_delivery"}
    final = world.at(7, 50).run("deliver")["status"]
    assert final in {"delivered", "already_delivered"}
    # One rejected request and exactly one accepted request.
    assert world.post.call_count == 2


def test_two_backups_after_a_rejection_send_once(world):
    from src import kv_client

    reply_once(world, telegram_reply(400, REJECTED))
    world.run("deliver")
    original, nested = world.redis.request, []

    def request(method, path, command):
        if (
            not nested
            and command[0] == "SET"
            and str(command[1]).startswith("digest:claim:")
        ):
            nested.append("running")
            nested[0] = world.at(7, 45).run("deliver")["status"]
        return original(method, path, command)

    kv_client._kv_request = request
    assert world.at(7, 45).run("deliver")["status"] == "already_delivered"
    assert nested == ["delivered"] and world.post.call_count == 2
