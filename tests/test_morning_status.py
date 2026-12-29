"""The operator view reads every record, changes none and hides secrets."""

import importlib.util
import json
from datetime import timedelta
from unittest.mock import Mock

import pytest
import requests

from tests.morning_support import World, telegram_reply

REJECTED = {"ok": False, "error_code": 400, "description": "Bad Request"}


@pytest.fixture
def world(monkeypatch, tmp_path):
    return World(monkeypatch, tmp_path)


def look(world, *, days_ago=0, archive=None):
    """Inspect a day while refusing every write to Redis and Git."""
    from src import kv_client, morning_status

    def read_only(method, path, command):
        assert command[0] == "GET", "The operator view tried to write"
        return world.redis.request(method, path, command)

    head, values = world.git("rev-parse", "digest-state"), dict(world.redis.values)
    original, kv_client._kv_request = kv_client._kv_request, read_only
    try:
        report = morning_status.inspect(
            world.day - timedelta(days=days_ago), world.utc(), archive or world.archive
        )
    finally:
        kv_client._kv_request = original
    assert world.redis.values == values
    assert world.git("rev-parse", "digest-state") == head
    json.dumps(report)
    return report, morning_status.exit_code(report)


def test_day_without_records_needs_nobody(world):
    report, code = look(world)
    assert code == 0 and not report["cases"] and not report["unreadable"]


def test_delivered_day_shows_each_record(world):
    world.ready().run("deliver")
    report, code = look(world)
    assert code == 0 and not report["cases"]
    assert report["claim"]["status"] == "delivered"
    assert report["claim"]["matches_morning_attempt"] is True
    assert report["intent"]["archived_outcome"] == "delivered"
    assert report["intent"]["topic"] == world.topic
    (attempt,) = report["attempts"]
    assert [e["event"] for e in attempt["events"]] == ["claimed", "delivered"]
    assert all(event["archived"] for event in attempt["events"])
    assert report["archive"]["ledger"][0]["delivery_status"] == "delivered"


def test_rejected_attempt_and_its_retry_do_not_conflict(world):
    replies = iter([telegram_reply(400, REJECTED), telegram_reply()])
    world.ready().post.side_effect = lambda *_, **__: next(replies)
    world.run("deliver")
    assert look(world)[1] == 0
    world.at(7, 45).run("deliver")
    report, code = look(world)
    assert code == 0 and len(report["attempts"]) == 2


def test_uncertain_delivery_needs_a_person(world):
    world.ready().post.side_effect = requests.ReadTimeout("late")
    world.run("deliver")
    report, code = look(world)
    assert code == 2 and set(report["cases"]) == {"uncertain_delivery"}


def test_open_send_is_in_progress_first_and_interrupted_later(world):
    world.ready().post.side_effect = SystemExit
    with pytest.raises(SystemExit):
        world.run("deliver")
    report, code = look(world.at(7, 40))
    assert code == 0 and set(report["cases"]) == {"send_in_progress"}
    report, code = look(world.at(7, 50))
    assert code == 2 and "interrupted_send" in report["cases"]
    # The next day shows why it is blocked, and a lost claim changes nothing.
    assert "previous_day_open" in look(world.at(7, 50, days=1))[0]["cases"]
    world.redis.values.pop(f"digest:claim:{world.start.date()}")
    report, code = look(world, days_ago=1)
    assert code == 2 and "interrupted_send" in report["cases"]


def test_pending_archive_is_automatic_until_its_evidence_can_expire(world, monkeypatch):
    from src import morning_archive

    world.ready()
    with monkeypatch.context() as patch:
        patch.setattr(morning_archive, "_stage_day", Mock(side_effect=OSError))
        world.run("deliver")
    report, code = look(world)
    assert code == 0 and set(report["cases"]) == {"archive_pending"}
    report, code = look(world.at(9, 0, days=5), days_ago=5)
    assert code == 2 and "evidence_expiring" in report["cases"]


def test_missed_and_quiet_days_are_distinct(world):
    world.ready().at(8).run("deliver")
    report, code = look(world)
    assert code == 0 and set(report["cases"]) == {"missed"}
    assert report["missed"] == "not_sent"
    world.assessment.update(exclusion="routine-bump")
    world.at(4, 30, days=1).run("collect")
    world.at(5, 0, days=1).run("prepare")
    world.at(7, 30, days=1).run("deliver")
    report, code = look(world)
    assert code == 0 and not report["cases"]
    assert report["preparation"]["status"] == "skipped"


def test_conflicting_records_need_a_person(world):
    world.ready().run("deliver")
    key = f"digest:claim:{world.day}"
    claim = json.loads(world.redis.values[key])
    world.redis.values[key] = json.dumps({**claim, "status": "ambiguous_delivery"})
    report, code = look(world)
    assert code == 2 and "conflicting_evidence" in report["cases"]


def test_current_senders_claim_is_identified(world):
    world.redis.values[f"digest:claim:{world.day}"] = json.dumps(
        {
            "owner": "run-1",
            "status": "delivered",
            "payload_hash": "f" * 64,
            "at": world.utc().isoformat(),
        }
    )
    report, code = look(world)
    assert code == 0 and report["claim"]["matches_morning_attempt"] is False


def test_unreadable_stores_are_named_and_never_look_clear(world, tmp_path):
    from src.git_digest_archive import DigestArchive

    world.ready().run("deliver")
    report, code = look(world, archive=DigestArchive(tmp_path / "missing.git"))
    assert code == 1 and report["unreadable"] == ["archive"]
    world.redis.values[f"digest:claim:{world.day}"] = '{"status": "unknown"}'
    report, code = look(world)
    assert code == 1 and report["unreadable"] == ["claim"]
    world.redis.fail = lambda _: True
    report, code = look(world)
    assert code == 1 and len(report["unreadable"]) == 7


def test_output_omits_owners_messages_and_credentials(world, monkeypatch):
    secrets = {
        "TELEGRAM_BOT_TOKEN": "bot-token-value",
        "TELEGRAM_CHAT_ID": "chat-id-value",
        "KV_REST_API_TOKEN": "redis-token-value",
    }
    for name, value in secrets.items():
        monkeypatch.setenv(name, value)
    world.ready().run("deliver")
    key = f"digest:claim:{world.day}"
    claim = json.loads(world.redis.values[key])
    claim.update(reason="failed with bot-token-value", owner="owner-value")
    world.redis.values[key] = json.dumps(claim)
    text = json.dumps(look(world)[0])
    for hidden in (*secrets.values(), "owner-value", claim["payload_hash"], "Resuming"):
        assert hidden not in text


def test_command_offers_no_way_to_change_a_record(capsys):
    assert importlib.util.find_spec("src.morning_status"), (
        "The operator view is required"
    )
    from src import morning_status

    for option in ("--unlock", "--force", "--resend"):
        with pytest.raises(SystemExit):
            morning_status.main([option])
    capsys.readouterr()


@pytest.mark.parametrize(
    "changes",
    [{"status": "unknown"}, {"at": "2026-12-15T07:30:00"}],
    ids=["status", "time"],
)
def test_claim_that_cannot_be_trusted_is_named_as_unreadable(world, changes):
    from src.digest_claim import claim_key

    world.ready().run("deliver")
    key = claim_key(str(world.day))
    world.redis.values[key] = json.dumps(
        {**json.loads(world.redis.values[key]), **changes}
    )
    report, code = look(world)
    assert report["unreadable"] == ["claim"] and code == 1


def test_command_prints_one_day_and_its_exit_code(world, monkeypatch, capsys):
    from src import morning_status

    world.ready().run("deliver")
    monkeypatch.setattr(morning_status, "DigestArchive", lambda _: world.archive)
    assert morning_status.main(["--day", str(world.day)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["day"] == str(world.day)
    assert printed["claim"]["status"] == "delivered"
