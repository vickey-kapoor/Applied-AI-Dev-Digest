"""Losing archive history never lets the morning path repeat a story."""

import importlib.util
import json
from datetime import timedelta

import pytest

from tests.morning_support import World


@pytest.fixture
def world(monkeypatch, tmp_path):
    assert importlib.util.find_spec("src.morning_deliver"), "Delivery is required"
    return World(monkeypatch, tmp_path)


def rows(world):
    return json.loads(world.archived())["digests"]


def deliver_and_rewind(world):
    """Deliver one day, then put digest-state back to its earlier head."""
    head = world.git("rev-parse", "digest-state").strip()
    world.ready()
    assert world.run("deliver")["status"] == "delivered"
    delivered = rows(world)[0]
    world.git("update-ref", "refs/heads/digest-state", head)
    assert rows(world)[0] != delivered
    return delivered


def test_rewound_archive_is_restored_before_selection(world):
    delivered = deliver_and_rewind(world)
    world.at(4, 30, days=1).run("collect")
    assert world.at(5, 0, days=1).run("prepare")["status"] == "skipped"
    assert delivered in rows(world)
    audit = world.archived("delivery_audit.jsonl")
    assert audit.count('"delivered"') == 1
    assert json.loads(world.archived("digest_history.jsonl"))["date"] == str(
        world.start.date()
    )
    world.at(7, 30, days=1).run("deliver")
    world.post.assert_called_once()


def test_rewind_after_preparation_is_restored_before_sending(world):
    delivered = deliver_and_rewind(world)
    world.topic += "-next"
    world.at(4, 30, days=1).ready()
    head = world.git("rev-parse", "digest-state~1").strip()
    world.git("update-ref", "refs/heads/digest-state", head)
    assert world.run("deliver")["status"] == "delivered"
    assert delivered in rows(world) and len(rows(world)) == 3


def test_history_that_cannot_be_restored_stops_selection_and_sending(world):
    """After the receipts expire, only a person can decide what was lost."""
    deliver_and_rewind(world)
    for key in list(world.redis.values):
        if key.startswith("archive:reconcile"):
            del world.redis.values[key]
    world.at(4, 30, days=20).run("collect")
    report = world.at(5, 0, days=20).run("prepare")
    assert report == {
        "stage": "prepare",
        "status": "failed",
        "reason": "archive_unsettled",
    }
    assert world.at(7, 30, days=20).run("deliver")["status"] == "archive_unsettled"
    world.post.assert_called_once()


def test_rejected_attempts_are_restored_after_a_rewind(world):
    from tests.morning_support import telegram_reply

    rejected = {"ok": False, "error_code": 400, "description": "Bad Request"}
    head = world.git("rev-parse", "digest-state").strip()
    world.ready()
    world.post.side_effect = lambda *_, **__: telegram_reply(400, rejected)
    world.run("deliver")
    assert "proven_non_delivery" in world.archived("delivery_audit.jsonl")
    world.git("update-ref", "refs/heads/digest-state", head)
    world.at(12).run("archive")
    assert "proven_non_delivery" in world.archived("delivery_audit.jsonl")


def test_outage_longer_than_the_evidence_does_not_block_later_mornings(world, tmp_path):
    from src.git_digest_archive import DigestArchive

    world.ready()
    original = world.archive
    real = original.read_history
    calls = []

    def outage():
        # The archive answers before the send and disappears right after it.
        calls.append(1)
        if world.post.called:
            raise OSError("Archive unavailable")
        return real()

    original.read_history = outage
    original.record_day = lambda **_: (_ for _ in ()).throw(OSError("unavailable"))
    assert world.run("deliver")["archive_settled"] is False
    # The frozen evidence expires during the outage.
    for key in list(world.redis.values):
        if key.startswith(("collection:", "digest:snapshot", "daily:snapshot")):
            del world.redis.values[key]
    world.archive = DigestArchive(world.remote)
    world.topic += "-next"
    world.at(4, 30, days=9).ready()
    assert world.run("deliver")["status"] == "delivered"
    days = [row["date"] for row in rows(world)]
    assert days[:2] == [str(world.day), str(world.day - timedelta(days=9))]
