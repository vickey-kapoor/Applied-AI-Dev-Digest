"""Damaged or unavailable records stop the morning path instead of reading as clear."""

import json
from datetime import datetime, timedelta

import pytest

from tests.morning_support import World


@pytest.fixture
def world(monkeypatch, tmp_path):
    return World(monkeypatch, tmp_path)


def unavailable(*_, **__):
    raise OSError("unavailable")


def test_preparation_waits_for_its_window(world):
    world.run("collect")
    assert world.at(4, 59).run("prepare")["status"] == "outside_window"
    assert world.at(6, 30).run("prepare")["status"] == "outside_window"
    world.model.chat.completions.create.assert_not_called()


def test_unsettled_archive_stops_preparation_and_recovery(world, monkeypatch):
    from src.morning import healthy

    world.run("collect")
    monkeypatch.setattr(world.archive, "read_files", unavailable)
    for hour, minute, stage in ((5, 0, "prepare"), (6, 30, "recover")):
        report = world.at(hour, minute).run(stage)
        assert report["reason"] == "archive_unsettled" and not healthy(report)
    world.model.chat.completions.create.assert_not_called()


def test_unarchived_missed_day_is_reported(world, monkeypatch):
    from src.morning import healthy

    world.run("collect")
    monkeypatch.setattr(world.archive, "record_day", unavailable)
    report = world.at(7, 30).run("recover")
    assert report["status"] == "missed" and report["archive_settled"] is False
    assert report["reason"] == "preparation_missing" and not healthy(report)


def test_unreadable_switch_means_inactive(world):
    assert world.run("collect", read_switch=unavailable)["status"] == "sender_inactive"


def test_a_clock_without_a_timezone_is_refused(world):
    with pytest.raises(ValueError, match="timezone"):
        world.run("collect", clock=lambda: datetime(2026, 12, 15, 4, 30))


def test_extra_credentials_stop_a_stage(world):
    held = frozenset({"TELEGRAM_BOT_TOKEN"})
    report = world.run("collect", credentials=held)
    assert report["status"] == "unexpected_credentials"
    assert report["names"] == ["TELEGRAM_BOT_TOKEN"]


def test_the_command_hides_a_failure_and_exits_nonzero(monkeypatch, capsys):
    from src import morning

    def fail(_):
        raise RuntimeError("secret detail")

    env = {
        "GITHUB_REPOSITORY": morning.REPOSITORY,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_RUN_ID": "1",
        "DIGEST_ACTIVE_SENDER": "morning",
        "OPENAI_API_KEY": "offline",
    }
    assert morning.from_environment(env).model_client().max_retries == 0
    monkeypatch.setitem(morning.STAGES, "prepare", fail)
    assert morning.main(["prepare"], env) == 1
    assert json.loads(capsys.readouterr().out) == {
        "stage": "prepare",
        "status": "unavailable",
    }


@pytest.mark.parametrize("record", [[], {"": "2026-12-01"}, {"item": "someday"}])
def test_damaged_list_of_known_deliveries_is_refused(world, record):
    from src import archive_recovery
    from src.morning import NAMESPACE

    world.redis.values[archive_recovery._key(NAMESPACE)] = json.dumps(record)
    with pytest.raises(ValueError):
        archive_recovery.missing_days(NAMESPACE, world.archive)


def test_a_delivery_that_nothing_can_restore_stops_selection(world):
    from src.archive_recovery import remember_delivery
    from src.morning import NAMESPACE

    remember_delivery(NAMESPACE, world.day - timedelta(days=20), "lost-item")
    world.run("collect")
    assert world.at(5).run("prepare")["reason"] == "archive_unsettled"


def test_writers_that_never_win_are_reported(world, monkeypatch):
    from src import archive_recovery, other_sender
    from src.morning import NAMESPACE

    world.redis.values[f"digest:claim:{world.day}"] = json.dumps(
        {"status": "delivered", "owner": "current", "top_paper_id": "story"}
    )
    for module in (archive_recovery, other_sender):
        monkeypatch.setattr(module, "kv_set_if_absent", lambda *_: False)
    with pytest.raises(RuntimeError):
        archive_recovery.remember_delivery(NAMESPACE, world.day, "story")
    with pytest.raises(RuntimeError):
        other_sender.remember_other_delivery(NAMESPACE, world.day)


def test_damaged_record_of_other_deliveries_is_refused(world):
    from src import other_sender
    from src.morning import NAMESPACE

    world.redis.values[other_sender._key(NAMESPACE)] = json.dumps(
        {str(world.day): {"status": "maybe", "top_paper_id": ""}}
    )
    with pytest.raises(ValueError):
        other_sender.read_other_deliveries(NAMESPACE)


def test_an_open_claim_takes_only_a_terminal_status_from_its_own_attempt(world):
    from src.digest_claim import settle_open_claim

    key = f"digest:claim:{world.day}"
    world.redis.values[key] = json.dumps(
        {"status": "sending", "owner": "prepared-a", "at": world.now.isoformat()}
    )
    before = world.redis.values[key]
    with pytest.raises(ValueError, match="terminal"):
        settle_open_claim(world.day, "sending", at=world.now, owner="prepared-a")
    for owner in ("prepared-b", "current"):
        assert not settle_open_claim(world.day, "delivered", at=world.now, owner=owner)
    assert world.redis.values[key] == before


def test_an_unrecorded_missed_day_is_never_reported_as_missed(world, monkeypatch):
    from src import morning_prepare
    from src.morning import healthy

    world.run("collect")
    monkeypatch.setattr(morning_prepare, "close_missed", unavailable)
    report = world.at(7, 30).run("recover")
    assert report["status"] == "state_unavailable" and not healthy(report)
