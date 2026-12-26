"""An archived delivery blocks its copies after it leaves the 72-hour pool."""

import importlib.util
import json
from datetime import timedelta

import pytest

from tests.morning_support import World

COPY = "https://blogs.nvidia.com/blog/copied-article"


@pytest.fixture
def world(monkeypatch, tmp_path):
    assert importlib.util.find_spec("src.morning"), "The morning path is required"
    return World(monkeypatch, tmp_path)


def publish(world, monkeypatch, url, text):
    """Replace the source with one article at another address."""
    from src import source_collection
    from src.source_collection import SourceItem, SourcePage

    item = SourceItem(url, world.utc() - timedelta(hours=6))
    world.sources = {
        name: lambda *_: SourcePage((item,), None) for name in world.sources
    }
    monkeypatch.setattr(
        source_collection,
        "fetch_article_with_provenance",
        lambda *_, **__: (text, "direct"),
    )


def deliver_then_wait(world, **failure):
    world.ready()
    if failure:
        world.post.side_effect = failure["error"]
    world.run("deliver")
    world.post.reset_mock()
    world.model.reset_mock()
    return world.at(4, 30, days=10)


@pytest.mark.parametrize("uncertain", [False, True])
def test_copy_of_an_old_delivery_is_excluded_without_a_paid_call(
    world, monkeypatch, uncertain
):
    import requests

    from src.morning import NAMESPACE
    from src.preparation_state import read_preparation
    from tests.morning_support import SUPPORT

    failure = {"error": requests.ReadTimeout("late")} if uncertain else {}
    deliver_then_wait(world, **failure)
    publish(
        world, monkeypatch, COPY, SUPPORT + "\nRepublished with a short introduction."
    )
    assert world.run("collect")["status"] == "confirmed"
    assert world.at(5, 1, days=10).run("prepare")["status"] == "skipped"
    decisions = read_preparation(NAMESPACE, world.day)["editorial"]["decisions"]
    assert set(decisions.values()) == {"previously-delivered"}
    world.model.chat.completions.create.assert_not_called()


def test_different_event_and_follow_up_stay_eligible(world, monkeypatch):
    from tests.morning_support import SUPPORT

    deliver_then_wait(world)
    publish(world, monkeypatch, COPY, "Postmortem: " + SUPPORT)
    world.run("collect")
    assert world.at(5, 1, days=10).run("prepare")["status"] == "ready"


def test_archive_keeps_the_headline_and_address_but_not_the_article(world):
    from src.constants import OPENAI_CHANGELOG_URL
    from tests.morning_support import SUPPORT

    world.ready().run("deliver")
    (row,) = map(
        json.loads,
        world.archived(f"candidates_archive/{world.day:%Y-%m}.jsonl").splitlines(),
    )
    assert row["title"] == SUPPORT and row["canonical_url"] == OPENAI_CHANGELOG_URL
    (event,) = world.archive.read_delivered_events("2026-01-01")
    assert event == {
        "day": str(world.day),
        "canonical_event_id": world.topic,
        "title": SUPPORT,
        "source_url": OPENAI_CHANGELOG_URL,
    }
    assert world.archive.read_delivered_events("2027-01-01") == ()


def test_title_is_short_and_falls_back_to_the_event_identity():
    assert importlib.util.find_spec("src.morning_archive")
    from src import morning_archive

    assert hasattr(morning_archive, "_title"), "Archived titles are required"
    record = {"canonical_id": "event", "evidence": "Published Dec 1\nstub"}
    assert morning_archive._title(record) == "event"
    record["evidence"] = "word " * 400
    assert len(morning_archive._title(record)) <= 300
