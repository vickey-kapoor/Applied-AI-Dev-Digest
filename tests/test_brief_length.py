"""A brief over the hard word limit is refused whole, never shortened."""

import pytest

from src.brief_model import draft_candidate
from src.prepared_brief import MAX_BRIEF_WORDS, prepare_brief
from tests.offline_stage import stage
from tests.test_editorial_v2 import DRAFT, ROW, SOURCE, client_for, reply
from tests.test_prepared_brief import _DRAFT, _EVIDENCE, _REVISION, _SOURCE


@pytest.fixture(autouse=True)
def without_an_api_key(monkeypatch):
    """Recorded replies run unmetered only where no paid call is possible."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)


def prepare(words):
    """Build a brief whose rendered message has exactly `words` words."""

    def build(filler):
        return prepare_brief(
            {**_DRAFT, "limitations": " ".join(["word"] * filler)},
            verified_primary_source=_SOURCE,
            evidence_revision=_REVISION,
            evidence_text=_EVIDENCE,
        )

    return build(1 + words - build(1).word_count)


def test_limit_is_inclusive_and_length_is_reported():
    brief = prepare(MAX_BRIEF_WORDS)
    assert brief.word_count == len(brief.payload.split()) == MAX_BRIEF_WORDS


@pytest.mark.parametrize("words", [MAX_BRIEF_WORDS + 1, 587])
def test_longer_brief_is_refused_with_its_length(words):
    with pytest.raises(ValueError, match=f"{words} words"):
        prepare(words)


def test_prompt_states_the_enforced_limit():
    client = client_for(reply(DRAFT))
    draft_candidate(client, SOURCE, v2=True)
    prompt = client.chat.completions.create.call_args.kwargs["messages"][0]["content"]
    assert "180 to 250 words" in prompt and f"over {MAX_BRIEF_WORDS} words" in prompt


def test_accepted_length_is_stored_with_the_brief(monkeypatch):
    client = client_for(reply({"assessments": [ROW]}), reply(DRAFT))
    _, state, _ = stage(monkeypatch, ["event"], client)
    assert state["editorial"]["word_count"] == len(state["payload"].split())


def test_long_draft_fails_for_retry_without_a_payload(monkeypatch):
    long_draft = {**DRAFT, "limitations": "word " * 500}
    client = client_for(reply({"assessments": [ROW]}), reply(long_draft))
    result, state, _ = stage(monkeypatch, ["event"], client)
    assert (result.status, result.reason) == ("failed", "draft_failed")
    assert "payload" not in state
