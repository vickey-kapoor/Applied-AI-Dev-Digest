"""A busy pool stays inside the paid limit and accounts for every candidate."""

import json
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src import editorial_v2
from src.prepare_snapshot import PreparationEvidence, prepare_evidence
from tests.test_editorial_v2 import DRAFT, ROW, TEXT, reply, stage

NOT_ASSESSED = "not-assessed"


def shortlist(evidence, limit):
    # Imported here so that the suite still collects on a revision without it.
    from src.editorial_shortlist import shortlist as choose

    return choose(evidence, limit)


NOW = datetime(2026, 12, 18, tzinfo=timezone.utc)
STRONG = (
    "The agent harness replays tool calls in a sandbox and cuts latency by 40% "
    "against the baseline benchmark. Code is available at github.com/example/replay."
)
HOSTS = ("openai.com", "github.com", "mistral.ai", "somewhere.example")
PLAIN = "A short note about the office move and what the team will do there next month."


@pytest.fixture(autouse=True)
def without_an_api_key(monkeypatch):
    """Recorded replies run unmetered only where no paid call is possible."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)


def item(number, text=STRONG, host="arxiv.org", hours=1):
    revision = f"{number:064x}"
    return PreparationEvidence(
        revision,
        f"https://{host}/{number}",
        NOW - timedelta(hours=hours),
        text,
        f"event-{number}",
    )


def pool(*items):
    return {entry.revision: entry for entry in items}


class Assessor:
    """Answer each batch from its own prompt, as the API would."""

    def __init__(self, *, truncate_call=None, **row):
        self.sizes = []
        self.drafts = 0
        self.truncate_call = truncate_call
        self.row = {**ROW, **row}
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **kwargs):
        if "assessments" not in json.dumps(kwargs["response_format"]):
            self.drafts += 1
            return reply(DRAFT)
        count = len(re.findall(r'"index": \d+', kwargs["messages"][0]["content"]))
        self.sizes.append(count)
        answer = reply(
            {"assessments": [{**self.row, "index": i} for i in range(count)]}
        )
        if self.truncate_call == len(self.sizes):
            answer.choices[0].finish_reason = "length"
        return answer


def test_paper_flood_cannot_displace_other_sources():
    papers = [item(n) for n in range(100)]
    blog = item(200, PLAIN, "openai.com", hours=70)
    changelog = item(201, PLAIN, "platform.claude.com", hours=70)
    chosen = shortlist(pool(*papers, blog, changelog), 15)
    assert {blog.revision, changelog.revision} <= chosen.selected.keys()
    assert len(chosen.selected) == 15 and len(chosen.omitted) == 87


def test_discovered_links_share_one_turn_whatever_their_host():
    links = [item(n, host=f"blog{n}.example") for n in range(30)]
    lab = item(200, PLAIN, "openai.com", hours=70)
    paper = item(201, PLAIN, hours=70)
    chosen = shortlist(pool(*links, lab, paper), 4)
    assert {lab.revision, paper.revision} <= chosen.selected.keys()
    assert {o["source"] for o in chosen.omitted.values()} == {"discovery"}


def test_every_candidate_is_kept_or_explained_in_a_stable_order():
    everything = pool(*(item(n, host=HOSTS[n % 4]) for n in range(40)))
    chosen = shortlist(everything, 25)
    assert not chosen.selected.keys() & chosen.omitted.keys()
    assert chosen.selected.keys() | chosen.omitted.keys() == everything.keys()
    assert sorted(o["position"] for o in chosen.omitted.values()) == list(range(26, 41))
    assert all(o["source"] and o["signals"] for o in chosen.omitted.values())
    assert chosen == shortlist(dict(reversed(everything.items())), 25)
    assert not shortlist(everything, 40).omitted


def test_signals_outrank_recency_and_bare_titles_wait():
    old_strong, new_plain = item(1, hours=70), item(2, PLAIN, hours=1)
    title = item(3, "Agent benchmark latency github API", "titles.example")
    chosen = shortlist(pool(old_strong, new_plain, title), 1)
    assert list(chosen.selected) == [old_strong.revision]
    # A bare title waits even when its source has had no turn yet.
    assert chosen.omitted[title.revision]["position"] == 3


@pytest.mark.parametrize("limit", [0, -1, True, 2.0])
def test_invalid_limit_is_refused(limit):
    with pytest.raises(ValueError, match="limit"):
        shortlist(pool(item(1)), limit)


def test_busy_day_is_bounded_batched_and_recorded(monkeypatch):
    client = Assessor()
    result, state, _ = stage(monkeypatch, [f"event-{n}" for n in range(126)], client)
    assert result.status == "ready"
    assert client.sizes == [15, 10] and client.drafts == 1
    editorial = state["editorial"]
    left_out = {k for k, v in editorial["decisions"].items() if v == NOT_ASSESSED}
    assert len(editorial["decisions"]) == 126 and len(left_out) == 101
    summary = editorial["shortlist"]
    assert (summary["limit"], summary["available"], summary["assessed"]) == (
        25,
        126,
        25,
    )
    assert summary["omitted"].keys() == left_out
    assert editorial["candidate_id"] not in left_out
    assert TEXT not in json.dumps(summary)


def test_quiet_busy_day_records_what_was_not_assessed(monkeypatch):
    client = Assessor(exclusion="generic-model")
    result, state, _ = stage(monkeypatch, [f"event-{n}" for n in range(30)], client)
    assert result.status == "skipped" and client.drafts == 0
    assert state["editorial"]["shortlist"]["available"] == 30
    assert list(state["editorial"]["decisions"].values()).count(NOT_ASSESSED) == 5


def test_only_candidate_from_the_excluded_list_never_wins(monkeypatch):
    client = Assessor(exclusion="market-business")
    result, state, _ = stage(monkeypatch, ["funding"], client)
    assert result.status == "skipped" and client.drafts == 0
    assert "payload" not in state


@pytest.mark.parametrize("call", [1, 2])
def test_one_truncated_batch_fails_the_whole_assessment(monkeypatch, call):
    client = Assessor(truncate_call=call)
    result, state, _ = stage(monkeypatch, [f"event-{n}" for n in range(30)], client)
    assert (result.status, result.reason) == ("failed", "assessment_failed")
    assert client.drafts == 0 and "payload" not in state


def test_delivered_events_do_not_use_up_the_limit(monkeypatch):
    client = Assessor()
    ids = [f"event-{n}" for n in range(30)]
    _, state, _ = stage(monkeypatch, ids, client, lambda _: set(ids[:5]))
    assert client.sizes == [15, 10]
    assert not state["editorial"]["shortlist"]["omitted"]


def test_limit_without_a_decision_log_is_refused():
    def never(*_):
        raise AssertionError("Nothing may be assessed")

    result = prepare_evidence(
        "offline",
        "snapshot",
        pool(item(1)),
        collection_complete=True,
        assess=never,
        draft=never,
        v2=False,
        read_delivered_identities=None,
        assessment_limit=1,
    )
    assert (result.status, result.reason) == ("failed", "assessment_failed")


def test_production_batches_stay_inside_the_reply_ceiling():
    from src.constants import OPENAI_MAX_TOKENS_RANKING

    # 18,184 output tokens for 24 candidates on 2026-12-23, drafts included.
    worst = 18_184 / 24
    assert editorial_v2.ASSESSMENT_BATCH_SIZE * worst < OPENAI_MAX_TOKENS_RANKING
