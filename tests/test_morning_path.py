"""Exercise a whole production morning with fakes only."""

import importlib.util
import json
from unittest.mock import Mock

import pytest

from tests.memory_redis import writes
from tests.morning_support import World


@pytest.fixture
def world(monkeypatch, tmp_path):
    return World(monkeypatch, tmp_path)


def forbidden(*_, **__):
    raise AssertionError("An inactive sender reached an outside service")


@pytest.mark.parametrize(
    "value", [None, "", "legacy", "Morning", "morning ", " morning", True]
)
def test_delivery_with_any_other_switch_value_touches_nothing(world, value):
    world.at(7, 30).redis.request = forbidden
    world.redis.fail = forbidden
    report = world.run(
        "deliver",
        read_switch=lambda: value,
        archive=Mock(side_effect=forbidden),
        sources=forbidden,
        model_client=forbidden,
        transport=forbidden,
    )
    assert report == {"stage": "deliver", "status": "sender_inactive"}
    world.post.assert_not_called()


def test_unreadable_switch_and_untrusted_run_refuse(world):
    world.ready()
    assert world.run("deliver", read_switch=forbidden)["status"] == "sender_inactive"
    assert world.run("deliver", trusted=False)["status"] == "untrusted_invocation"
    world.post.assert_not_called()
    assert world.redis.claim(world.day) is None


def test_switch_change_after_start_never_takes_the_claim(world):
    world.ready()
    answers = iter(["morning"])
    report = world.run("deliver", read_switch=lambda: next(answers, "legacy"))
    assert report["status"] == "sender_inactive"
    assert world.redis.claim(world.day) is None
    world.post.assert_not_called()


def test_switch_change_after_the_claim_still_prevents_the_request(world):
    world.ready()
    answers = iter(["morning", "morning"])
    report = world.run("deliver", read_switch=lambda: next(answers, "legacy"))
    assert report["status"] == "proven_non_delivery"
    world.post.assert_not_called()


def test_full_morning_sends_once_and_archives(world):
    from src.morning import NAMESPACE, healthy
    from src.preparation_state import read_preparation

    world.ready()
    assert world.model.chat.completions.create.call_count == 2
    prepared = read_preparation(NAMESPACE, world.day)
    fetched = world.fetches.call_count
    report = world.run("deliver", sources=forbidden, model_client=forbidden)
    assert report["status"] == "delivered" and healthy(report)
    (call,) = world.post.call_args_list
    assert call.kwargs["json"]["text"] == prepared["payload"]
    assert call.kwargs["allow_redirects"] is False
    # The claim is the record that the current sender checks.
    assert world.redis.claim(world.day)["status"] == "delivered"
    row = json.loads(world.archived())["digests"][0]
    assert row["delivery_status"] == "delivered"
    assert row["canonical_event_id"] == world.topic

    backup = world.at(7, 45).run("deliver")
    assert backup["status"] == "already_delivered" and healthy(backup)
    world.post.assert_called_once()
    assert world.fetches.call_count == fetched

    # The next morning does not select the same event.
    world.at(4, 30, days=1).run("collect")
    assert world.at(5, 0, days=1).run("prepare")["status"] == "skipped"
    assert world.model.chat.completions.create.call_count == 2


@pytest.mark.parametrize("status", ["sending", "delivered", "ambiguous_delivery"])
def test_current_senders_claim_blocks_preparation_spend_and_delivery(world, status):
    key = f"digest:claim:{world.day}"
    claim = json.dumps({"owner": "current", "status": status, "payload_hash": "x"})
    world.redis.values[key] = claim
    world.at(4, 30).run("collect")
    assert world.at(5).run("prepare", model_client=forbidden)["status"] == "held"
    del world.redis.values[key]
    world.ready()
    world.redis.values[key] = claim
    assert world.run("deliver")["status"] == "held"
    assert world.redis.values[key] == claim
    world.post.assert_not_called()


def test_morning_claim_blocks_the_current_sender(world):
    from src.digest_claim import acquire_sending_claim, can_send_today

    world.ready().run("deliver")
    assert can_send_today() is False
    assert acquire_sending_claim(message="another digest")[0] is False


@pytest.mark.parametrize(
    ("hour", "minute", "sends"), [(7, 29, 0), (7, 30, 1), (7, 59, 1), (8, 0, 0)]
)
def test_only_the_approved_window_sends(world, hour, minute, sends):
    from src.morning import healthy

    report = world.ready().at(hour, minute).run("deliver")
    assert world.post.call_count == sends
    assert healthy(report) is bool(sends)


def test_window_closing_during_the_attempt_prevents_the_request(world):
    world.ready().at(7, 59)
    original = world.redis.request

    def request(method, path, command):
        if command[0] == "SET" and str(command[1]).startswith("delivery:intent:"):
            world.at(8)
        return original(method, path, command)

    from src import kv_client

    kv_client._kv_request = request
    assert world.run("deliver")["status"] == "proven_non_delivery"
    world.post.assert_not_called()


def test_quiet_day_is_silent_healthy_and_final(world):
    from src.morning import healthy

    world.assessment.update(exclusion="routine-bump")
    world.at(4, 30).run("collect")
    assert world.at(5).run("prepare")["status"] == "skipped"
    assert world.at(6, 30).run("recover")["status"] == "no_action"
    for minute in (30, 45):
        report = world.at(7, minute).run("deliver")
        assert report["status"] == "skipped" and healthy(report)
    world.post.assert_not_called()
    assert json.loads(world.archived())["digests"][0]["delivery_status"] == "skipped"


def test_recovery_repairs_preparation_and_leaves_ready_work_alone(world):
    from src.morning import healthy

    world.at(4, 30).run("collect")
    assert world.at(6, 30).run("recover")["status"] == "completed"
    again = world.at(7, 5).run("recover", model_client=forbidden)
    assert again["status"] == "no_action" and healthy(again)
    assert world.at(7, 30).run("deliver")["status"] == "delivered"


def test_unavailable_archive_stops_spending_and_sending(world, tmp_path):
    from src.git_digest_archive import DigestArchive

    world.ready().run("deliver")
    missing = DigestArchive(tmp_path / "missing.git")
    world.post.reset_mock()
    world.topic += "-next"
    world.at(4, 30, days=1).ready()
    assert world.run("deliver", archive=missing)["status"] == "archive_unsettled"
    world.post.assert_not_called()
    assert world.redis.claim(world.day) is None
    # The backup can still send after the archive returns.
    assert world.at(7, 45, days=1).run("deliver")["status"] == "delivered"


def test_uncertain_send_is_never_repeated(world):
    from src.morning import healthy

    world.ready()
    world.post.side_effect = SystemExit
    with pytest.raises(SystemExit):
        world.run("deliver")
    world.post.side_effect = None
    report = world.at(7, 45).run("deliver")
    assert report["status"] == "held" and not healthy(report)
    world.topic += "-next"
    # That run is over by the next day. Its story stays closed, but a new one may go.
    assert world.at(7, 30, days=1).run("deliver")["status"] != "delivered"
    world.post.assert_called_once()
    rows = json.loads(world.archived())["digests"]
    outcomes = {row["date"]: row["delivery_status"] for row in rows}
    assert outcomes[str(world.start.date())] == "ambiguous_delivery"


@pytest.mark.parametrize("moment", ["before-request", "during-request"])
def test_interrupted_run_blocks_neither_the_next_day_nor_its_own_lock(world, moment):
    day = world.ready().day
    reply = world.post.side_effect
    if moment == "during-request":
        world.post.side_effect = SystemExit
    else:

        def stop(command):
            reserved = any(
                key.startswith("delivery:intent:") for key in world.redis.values
            )
            if reserved and command[1] == f"digest:claim:{day}":
                raise SystemExit
            return False

        world.redis.fail = stop
    with pytest.raises(SystemExit):
        world.run("deliver")
    world.redis.fail = lambda _: False
    world.post.side_effect = reply
    assert world.at(7, 45).run("deliver")["status"] == "held"
    sent = world.post.call_count
    # The same story is excluded, because it may have arrived.
    world.at(4, 30, days=1).run("collect")
    assert world.at(5, 0, days=1).run("prepare")["status"] == "skipped"
    world.topic += "-next"
    world.at(4, 30, days=2).ready()
    assert world.run("deliver")["status"] == "delivered"
    assert world.post.call_count == sent + 1


def test_lost_archive_write_is_repaired_without_sending(world, monkeypatch):
    from src import morning_archive
    from src.morning import healthy

    world.ready()
    with monkeypatch.context() as patch:
        patch.setattr(
            morning_archive.archive_batch, "replay_day", Mock(side_effect=OSError)
        )
        report = world.run("deliver")
    assert report["status"] == "delivered" and report["archive_settled"] is False
    assert not healthy(report)
    repaired = world.at(12).run("archive", transport=forbidden, model_client=forbidden)
    assert repaired["status"] == "archived"
    assert json.loads(world.archived())["digests"][0]["telegram_sent"] is True
    world.post.assert_called_once()


def test_unavailable_redis_is_an_error_not_a_quiet_day(world, monkeypatch, capsys):
    from src import morning

    world.ready()
    world.redis.fail = lambda _: True
    monkeypatch.setattr(morning, "from_environment", lambda _: world.runtime())
    assert morning.main(["deliver"], {}) == 1
    assert json.loads(capsys.readouterr().out)["status"] in {
        "unavailable",
        "archive_unsettled",
    }
    world.post.assert_not_called()


@pytest.mark.parametrize("day", [(2026, 3, 8), (2026, 11, 1)])
def test_daylight_saving_days_use_chicago_wall_time(monkeypatch, tmp_path, day):
    assert importlib.util.find_spec("src.morning"), "The morning path is required"
    world = World(monkeypatch, tmp_path, day)
    world.ready()
    assert world.at(7, 29).run("deliver")["status"] == "outside_window"
    assert world.at(7, 30).run("deliver")["status"] == "delivered"


def test_delivery_command_is_off_by_default_and_needs_its_own_credentials(
    monkeypatch, capsys
):
    assert importlib.util.find_spec("src.morning_deliver"), "Delivery is required"
    from src import kv_client, morning

    monkeypatch.setattr(kv_client, "_kv_request", forbidden)
    assert morning.main(["deliver"], {}) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "sender_inactive"
    with pytest.raises(KeyError):
        morning.from_environment({}).transport()


@pytest.mark.parametrize("stage", ["deliver", "archive"])
def test_delivery_stages_cannot_obtain_a_paid_client(world, monkeypatch, stage):
    from src import morning

    received = []
    monkeypatch.setitem(
        morning.STAGES, stage, lambda runtime: received.append(runtime) or {}
    )
    world.run(stage)
    with pytest.raises(RuntimeError):
        received[0].model_client()


def test_nothing_is_sent_without_lasting_evidence(world):
    """A brief that nothing can archive later must not be sent."""
    world.ready()
    for key in list(world.redis.values):
        if key.startswith("archive:evidence:"):
            del world.redis.values[key]
    healthy = world.redis.fail
    world.redis.fail = writes("archive:evidence:")
    refused = world.run("deliver")
    assert refused["status"] not in {"delivered", "ambiguous_delivery"}
    world.post.assert_not_called()
    assert world.redis.claim(world.day) is None
    # The same morning can still send once the record can be written.
    world.redis.fail = healthy
    assert world.run("deliver")["status"] == "delivered"


def test_a_send_that_nothing_archived_survives_any_outage(world, monkeypatch):
    from src import morning_deliver

    world.ready()
    with monkeypatch.context() as patch, pytest.raises(SystemExit):
        patch.setattr(morning_deliver, "settle_today", Mock(side_effect=SystemExit))
        world.run("deliver")
    for key in list(world.redis.values):
        if key in world.redis.expiring:
            del world.redis.values[key]
    assert world.at(8, 10, days=20).run("archive")["status"] == "archived"
    row = json.loads(world.archived())["digests"][0]
    assert (row["date"], row["delivery_status"]) == ("2026-12-15", "delivered")
    assert world.post.call_count == 1
