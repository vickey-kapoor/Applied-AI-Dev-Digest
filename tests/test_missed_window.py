"""A missed morning is terminal, and neither a quiet day nor a failed retry."""

import importlib.util
import json

import pytest
import requests

from tests.morning_support import World, telegram_reply

REJECTED = {"ok": False, "error_code": 400, "description": "Bad Request"}


@pytest.fixture
def world(monkeypatch, tmp_path):
    assert importlib.util.find_spec("src.morning"), "The morning path is required"
    return World(monkeypatch, tmp_path)


def rows(world):
    return json.loads(world.archived())["digests"]


def broken_model(world):
    world.model.chat.completions.create.side_effect = ValueError("model down")


def test_late_dispatch_records_the_missed_brief(world):
    from src.morning import healthy

    world.ready()
    report = world.at(8).run("deliver")
    assert report["status"] == "missed" and not healthy(report)
    assert report["reason"] == "not_sent"
    row = rows(world)[0]
    assert row["delivery_status"] == "missed" and row["missed_reason"] == "not_sent"
    assert not world.archived("abstentions.jsonl")
    # The state is final, even if a later runner has a slow clock.
    assert world.at(7, 50).run("deliver")["status"] == "missed"
    world.post.assert_not_called()
    assert world.redis.claim(world.day) is None
    assert len(rows(world)) == 2


@pytest.mark.parametrize("stage", ["recover", "deliver"])
def test_unprepared_day_is_missed_once_preparation_has_closed(world, stage):
    broken_model(world)
    world.at(4, 30).run("collect")
    assert world.at(5).run("prepare")["status"] == "failed"
    assert world.at(7, 29).run("deliver")["status"] != "missed"
    report = world.at(7, 30).run(stage)
    assert report["status"] == "missed"
    assert report["reason"] == "preparation_failed:assessment_failed"
    world.at(7, 45).run("deliver")
    assert rows(world)[0]["delivery_status"] == "missed"
    world.post.assert_not_called()


def test_quiet_day_is_not_missed(world):
    """Supported control: a justified skip stays a skip after the window."""
    world.assessment.update(exclusion="routine-bump")
    world.at(4, 30).run("collect")
    world.at(5).run("prepare")
    assert world.at(9).run("deliver")["status"] == "skipped"
    assert rows(world)[0]["delivery_status"] == "skipped"


def test_delivered_or_uncertain_day_is_not_missed(world):
    world.ready().run("deliver")
    assert world.at(9).run("deliver")["status"] == "already_delivered"
    world.topic += "-next"
    world.at(4, 30, days=1).ready()
    world.post.side_effect = requests.ReadTimeout("late")
    world.run("deliver")
    assert world.at(9, 0, days=1).run("deliver")["status"] == "ambiguous_delivery"
    statuses = [row["delivery_status"] for row in rows(world)]
    assert statuses == ["ambiguous_delivery", "delivered", "delivered"]


def test_interrupted_send_is_uncertain_rather_than_missed(world):
    world.ready()
    world.post.side_effect = SystemExit
    with pytest.raises(SystemExit):
        world.run("deliver")
    assert world.at(9).run("deliver")["status"] == "held"
    assert world.at(9, 0, days=1).run("archive")["status"] == "archived"
    assert rows(world)[0]["delivery_status"] == "ambiguous_delivery"


def test_rejected_attempts_end_as_a_missed_day_with_their_audit(world):
    world.ready()
    world.post.side_effect = lambda *_, **__: telegram_reply(400, REJECTED)
    world.run("deliver")
    world.at(7, 45).run("deliver")
    assert rows(world)[0]["date"] != str(world.day)
    report = world.at(8, 1).run("deliver")
    assert report["status"] == "missed" and report["reason"] == "rejected"
    assert rows(world)[0]["delivery_status"] == "missed"
    assert len(world.archived("delivery_audit.jsonl").splitlines()) == 4


def test_current_senders_claim_is_never_reported_as_missed(world):
    world.ready()
    world.redis.values[f"digest:claim:{world.day}"] = json.dumps(
        {"owner": "current", "status": "delivered", "payload_hash": "x"}
    )
    assert world.at(8).run("deliver")["status"] != "missed"


def test_next_run_records_a_day_without_any_delivery_dispatch(world):
    world.ready()
    world.at(4, 30, days=1).run("collect")
    assert world.at(5, 0, days=1).run("prepare")["status"] == "ready"
    dates = {row["date"]: row["delivery_status"] for row in rows(world)}
    assert dates[str(world.start.date())] == "missed"
    # Days before the path collected anything are not reported.
    assert set(dates) == {str(world.start.date()), "2026-12-01"}


def test_next_day_respects_the_current_senders_ledger(world):
    world.ready()
    ledger = json.loads(world.legacy.read_text())
    ledger["digests"].append(
        {
            "date": str(world.day),
            "run_at": f"{world.day}T18:00:00+00:00",
            "telegram_sent": True,
            "top_paper_id": "fedcba9876543210",
        }
    )
    world.legacy.write_text(json.dumps(ledger))
    world.at(9, 0, days=1).run("archive")
    assert len(rows(world)) == 1


def test_late_dispatch_respects_a_delivery_that_only_the_ledger_shows(world):
    """The current sender delivered today, but its claim is gone."""
    from src.missed_day import read_missed
    from src.morning import NAMESPACE

    world.ready()
    ledger = json.loads(world.legacy.read_text())
    ledger["digests"].insert(
        0,
        {
            "date": str(world.day),
            "run_at": f"{world.day}T13:35:00+00:00",
            "telegram_sent": True,
            "delivery_status": "delivered",
            "top_paper_id": "another-story",
        },
    )
    world.legacy.write_text(json.dumps(ledger))
    world.at(8, 5).run("deliver")
    assert read_missed(NAMESPACE, world.day) is None
    world.post.assert_not_called()
    # The next morning is not blocked by a conflicting archive batch.
    world.at(4, 30, days=1).run("collect")
    assert world.at(5, days=1).run("prepare")["status"] in {"ready", "skipped"}
