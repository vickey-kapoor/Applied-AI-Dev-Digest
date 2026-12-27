"""The morning path honours a delivery that only the current sender's claim shows."""

import importlib.util
import json

import pytest

from tests.morning_support import World


@pytest.fixture
def world(monkeypatch, tmp_path):
    assert importlib.util.find_spec("src.morning"), "The morning path is required"
    return World(monkeypatch, tmp_path)


def legacy_claim(world, status="delivered", **fields):
    """Leave the claim that the current sender writes, without a ledger row."""
    from src.constants import OPENAI_CHANGELOG_URL
    from src.json_exporter import _paper_id_for_item

    item = {"url": OPENAI_CHANGELOG_URL, "identity": world.topic}
    world.redis.values[f"digest:claim:{world.day}"] = json.dumps(
        {
            "owner": "5150-abc",
            "status": status,
            "payload_hash": "f" * 64,
            "at": world.utc().isoformat(),
            "crossed_midnight": False,
            "top_paper_id": _paper_id_for_item(item),
            **fields,
        }
    )
    return f"digest:claim:{world.day}"


def prepare(world, days):
    world.at(4, 30, days=days).run("collect")
    return world.at(5, 0, days=days).run("prepare")


def test_story_from_an_unrecorded_delivery_is_not_sent_again(world):
    key = legacy_claim(world.at(12))
    assert prepare(world, 1)["status"] == "skipped"
    # The claim expires after two days. What it proved must outlive it.
    del world.redis.values[key]
    assert prepare(world, 2)["status"] == "skipped"
    world.model.chat.completions.create.assert_not_called()


def test_unrecorded_delivery_is_never_archived_as_missed(world):
    world.at(4, 30).run("collect")
    key = legacy_claim(world.at(12))
    prepare(world, 1)
    del world.redis.values[key]
    prepare(world, 2)
    dates = {
        row["date"]: row.get("delivery_status")
        for row in json.loads(world.archived())["digests"]
    }
    assert dates.get(str(world.start.date())) != "missed"


@pytest.mark.parametrize(
    "fields", [{"status": "ambiguous_delivery"}, {"top_paper_id": ""}]
)
def test_unrecorded_send_without_a_known_story_stops_selection(world, fields):
    claim = {"status": "delivered", **fields}
    key = legacy_claim(
        world.at(12), claim.pop("status"), **{"top_paper_id": "", **claim}
    )
    report = prepare(world, 1)
    assert (report["status"], report["reason"]) == (
        "failed",
        "event_history_unavailable",
    )
    # A ledger row for that day supplies the story and clears the stop.
    ledger = json.loads(world.legacy.read_text())
    ledger["digests"].insert(
        0,
        {
            "date": str(world.start.date()),
            "run_at": f"{world.start.date()}T18:00:00+00:00",
            "telegram_sent": True,
            "delivery_status": "delivered",
            "top_paper_id": "another-story",
        },
    )
    world.legacy.write_text(json.dumps(ledger))
    assert key in world.redis.values
    assert world.at(6, 30, days=1).run("recover")["status"] == "completed"


def test_delivered_claim_with_a_ledger_row_changes_nothing(world):
    legacy_claim(world.at(12), top_paper_id="another-story")
    assert prepare(world, 1)["status"] == "ready"


def test_a_day_the_ledger_shows_as_sent_is_never_marked_missed(world):
    """The current sender delivered, but its claim is gone and nothing was prepared."""
    from src.missed_day import read_missed
    from src.morning import NAMESPACE

    world.at(4, 30).run("collect")
    ledger = json.loads(world.legacy.read_text())
    ledger["digests"].insert(
        0,
        {
            "date": str(world.day),
            "run_at": f"{world.day}T12:30:00+00:00",
            "telegram_sent": True,
            "delivery_status": "delivered",
            "top_paper_id": "another-story",
        },
    )
    world.legacy.write_text(json.dumps(ledger))
    world.at(8, 5).run("recover")
    assert read_missed(NAMESPACE, world.start.date()) is None
