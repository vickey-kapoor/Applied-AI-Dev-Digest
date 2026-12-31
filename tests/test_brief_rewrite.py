"""A draft too long to send goes back once with its word count."""

import re

import pytest

from src import failure_notes
from src.brief_model import draft_candidate
from tests.test_editorial_v2 import DRAFT, ROW, SOURCE, client_for, reply, stage

LONG = {**DRAFT, "limitations": "It has limits. " * 90}
ASSESSED = {"assessments": [ROW]}


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    """Recorded replies run unmetered only where no paid call is possible."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    failure_notes.drain()
    yield
    failure_notes.drain()


def prompts(client):
    calls = client.chat.completions.create.call_args_list
    return [call.kwargs["messages"][0]["content"] for call in calls]


def test_a_long_draft_is_shortened_once_and_accepted(monkeypatch):
    client = client_for(reply(ASSESSED), reply(LONG), reply(DRAFT))
    result, state, _ = stage(monkeypatch, ["event"], client)
    assert (result.status, len(prompts(client))) == ("ready", 3)
    assert DRAFT["what_changed"] in state["payload"]
    assert "It has limits." not in state["payload"]
    assert state["editorial"]["word_count"] <= 300


def test_the_rewrite_sees_the_evidence_the_draft_and_its_length(monkeypatch):
    client = client_for(reply(ASSESSED), reply(LONG), reply(DRAFT))
    stage(monkeypatch, ["event"], client)
    _, first, *rewrite = prompts(client)
    assert rewrite and rewrite[0].startswith(first)
    added = rewrite[0].removeprefix(first)
    words = int(re.search(r"it has (\d+) words", added)[1])
    causes = failure_notes.drain()
    assert words > 300 and "at most 200 words" in added
    assert "BEGIN DRAFT" in added and "It has limits." in added
    assert len(causes) == 1 and f"({words} words)" in causes[0]
    assert "It has limits" not in causes[0]


def test_a_rewrite_that_is_still_too_long_fails_with_its_length(monkeypatch):
    client = client_for(reply(ASSESSED), reply(LONG), reply(LONG), reply(DRAFT))
    result, state, _ = stage(monkeypatch, ["event"], client)
    assert (result.status, result.reason) == ("failed", "draft_failed")
    assert "payload" not in state
    assert len(prompts(client)) == 3
    assert re.search(r"render_brief:\d+", failure_notes.drain()[-1])


def test_a_rewrite_must_pass_the_fact_check(monkeypatch):
    invented = {**DRAFT, "limitations": "Needs 999 GB."}
    client = client_for(reply(ASSESSED), reply(LONG), reply(invented))
    result, state, _ = stage(monkeypatch, ["event"], client)
    assert (result.status, len(prompts(client))) != ("ready", 3)
    assert "payload" not in state
    assert len(prompts(client)) == 3


def test_a_draft_that_fits_is_never_rewritten(monkeypatch):
    client = client_for(reply(ASSESSED), reply(DRAFT))
    result, _, _ = stage(monkeypatch, ["event"], client)
    assert (result.status, len(prompts(client))) == ("ready", 2)
    assert failure_notes.drain() == []


def test_other_callers_never_pay_for_a_rewrite():
    client = client_for(reply(LONG), reply(DRAFT))
    draft = draft_candidate(client, SOURCE, v2=True)
    assert draft["limitations"] == LONG["limitations"]
    assert len(prompts(client)) == 1


def test_a_draft_far_over_the_limit_fails_at_once_with_its_length(monkeypatch):
    client = client_for(
        reply(ASSESSED), reply({**DRAFT, "limitations": "word " * 700}), reply(DRAFT)
    )
    result, _, _ = stage(monkeypatch, ["event"], client)
    assert (result.reason, len(prompts(client))) == ("draft_failed", 2)
    assert re.search(r"\(7\d\d words\)", failure_notes.drain()[-1])
