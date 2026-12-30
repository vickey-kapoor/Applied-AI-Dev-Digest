"""One answer that does not check out costs one story, never the whole morning."""

import json

import pytest

from tests.morning_support import SUPPORT, World, model_reply

STORIES = {
    "good": SUPPORT,
    "bad": "A scheduler places inference batches on idle accelerators overnight.",
}


@pytest.fixture
def world(monkeypatch, tmp_path):
    from src.constants import OPENAI_CHANGELOG_SOURCE, OPENAI_CHANGELOG_URL
    from src.source_collection import ChangelogEntry, SourcePage

    world = World(monkeypatch, tmp_path)
    world.answers = {}

    def fetch(*_):
        return SourcePage(
            tuple(
                ChangelogEntry(
                    OPENAI_CHANGELOG_URL,
                    world.utc(),
                    f"openai-changelog:2026-12-14:{name}",
                    text,
                )
                for name, text in STORIES.items()
            ),
            None,
        )

    world.sources = {OPENAI_CHANGELOG_SOURCE: fetch}
    ordinary = world.model.chat.completions.create.side_effect

    def complete(**kwargs):
        required = kwargs["response_format"]["json_schema"]["schema"]["required"]
        if "assessments" not in required:
            return ordinary(**kwargs)
        prompt = kwargs["messages"][-1]["content"]
        order = sorted(STORIES, key=lambda name: prompt.index(STORIES[name]))
        return model_reply(
            {
                "assessments": [
                    {
                        **world.assessment,
                        "index": index,
                        "support": STORIES[name],
                        **world.answers.get(name, {}),
                    }
                    for index, name in enumerate(order)
                ]
            }
        )

    world.model.chat.completions.create.side_effect = complete
    return world


def prepare(world):
    from src.morning import NAMESPACE
    from src.preparation_state import read_preparation

    assert world.at(4, 30).run("collect")["status"] == "confirmed"
    report = world.at(5, 1).run("prepare")
    return report, read_preparation(NAMESPACE, world.day)


BAD = {
    "altered quote": {"support": "A scheduler places batches on some idle machines."},
    "short quote": {"support": "idle accelerators overnight"},
    "contradictory scores": {"primary_evidence": False, "support": ""},
}


@pytest.mark.parametrize("answer", BAD.values(), ids=BAD)
def test_the_other_story_is_still_prepared(world, answer):
    world.answers["bad"] = answer
    report, prepared = prepare(world)
    assert report["status"] == "ready"
    decisions = prepared["editorial"]["decisions"]
    assert sorted(decisions.values()) == ["selected", "unverified-assessment"]
    assert prepared["editorial"]["canonical_event_id"].endswith(":good")
    # One assessment and one draft, exactly as on an ordinary day.
    assert world.model.chat.completions.create.call_count == 2


def test_two_valid_answers_are_both_judged(world):
    report, prepared = prepare(world)
    assert report["status"] == "ready"
    decisions = prepared["editorial"]["decisions"]
    assert sorted(decisions.values()) == ["lower-ranked", "selected"]


def test_a_dropped_story_never_makes_a_quiet_day(world):
    """Nobody judged it, so the recovery at 06:30 must still get its chance."""
    world.answers = {
        "bad": BAD["altered quote"],
        "good": {"exclusion": "routine-bump"},
    }
    report, _ = prepare(world)
    assert (report["status"], report["reason"]) == ("failed", "assessment_failed")
    world.answers["bad"] = {}
    assert world.at(6, 30).run("recover")["status"] == "completed"


def test_the_dropped_story_is_archived_with_its_reason(world):
    world.answers["bad"] = BAD["altered quote"]
    prepare(world)
    assert world.at(7, 30).run("deliver")["status"] == "delivered"
    rows = world.archived("candidates_archive/2026-12.jsonl").splitlines()
    reasons = {json.loads(row)["rejection_reason"] for row in rows}
    assert reasons == {"", "unverified-assessment"}
