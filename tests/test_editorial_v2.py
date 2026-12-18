"""Exercise V2 on synthetic evidence, fake Redis and recorded model replies."""

import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src import collection_store, kv_client, preparation_stage, preparation_state
from src.prepare_snapshot import PreparationEvidence
from src.shadow_rehearsal import _MemoryRedis

NOW = datetime(2026, 12, 18, 11, tzinfo=timezone.utc)
SLOT = NOW - timedelta(hours=1)
TEXT = "The runtime stores tool identifiers before replay and skips completed calls."
URL = "https://example.org/replay"
DRAFT = {
    "what_changed": "The runtime now supports resuming tool calls.",
    "how_it_works": "It stores tool identifiers and skips completed calls during replay.",
    "architecture_mechanism": "The runtime reads the saved tool identifiers on restart.",
    "why_it_matters": "Resuming can avoid repeated work.",
    "limitations": "Not stated.",
    "practical_experiment": "Compare duplicate calls after a restart with and without saved identifiers.",
}
ROW = dict(
    index=0,
    domain="agent-harnesses",
    exclusion=None,
    support=TEXT,
    primary_evidence=True,
    substantive=True,
    experiment=2,
    evidence=2,
    project_fit=True,
)
SOURCE = PreparationEvidence("a" * 64, URL, SLOT, TEXT, "tool-v1")
ROOT = Path(__file__).resolve().parents[1] / "evals"


def api():
    assert importlib.util.find_spec("src.editorial_v2"), (
        "V2 editorial preparation is required"
    )
    from src import editorial_v2

    return editorial_v2


def reply(obj, *, refusal=None):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                finish_reason="stop",
                message=SimpleNamespace(content=json.dumps(obj), refusal=refusal),
            )
        ],
        usage=None,
    )


def client_for(*replies):
    client = Mock()
    client.chat.completions.create.side_effect = list(replies)
    return client


def test_scope_replay_and_frozen_split_guards(tmp_path):
    api()
    from src.scope_replay import evaluate_scope

    suites = evaluate_scope(ROOT)
    for suite in suites.values():
        assert suite["eligible_domains"] == suite["exclusion_types"] == 7
        assert suite["total_items"] == 21 and suite["eligible"] == 9
        assert not suite["failures"]
    names = ["v2_scope_dataset.json", "v2_scope_holdout.json"]
    first, last = [json.loads((ROOT / n).read_text()) for n in names]

    def run():
        for name, data in zip(names, (first, last)):
            (tmp_path / name).write_text(json.dumps(data))
        return evaluate_scope(tmp_path)

    last["expected_ranking"].reverse()
    last["cases"][0]["expected"] = "insubstantial"
    assert set(run()["holdout"]["failures"]) == {"browser", "ranking"}
    last["cases"][0]["assessment"]["domain"] = None
    assert "coverage" in run()["holdout"]["failures"]
    last["cases"][0]["source"] = first["cases"][0]["source"].upper()
    with pytest.raises(ValueError, match="overlapping"):
        run()
    first["version"] = 1
    with pytest.raises(ValueError, match="version"):
        run()


@pytest.mark.parametrize(
    "edit",
    [
        {"exclusion": "unknown"},
        {"support": "An unrelated claim from elsewhere."},
        {"support": "tool identifiers"},
        {"support": None},
        {"index": True},
        {"evidence": 0},
        {"domain": "finance"},
        {"experiment": True},
        {"primary_evidence": False, "evidence": 0},
        {"unexpected": True},
    ],
)
def test_v2_rejects_bad_support_or_shape(edit):
    model = api()
    client = client_for(reply({"assessments": [{**ROW, **edit}]}))
    with pytest.raises(ValueError):
        model.assess_editorial_pool(client, (SOURCE,), v2=True)


def test_v2_model_contracts_and_trusted_citation():
    model = api()
    from src.editorial_scope import Exclusion
    from src.editorial_selection import Domain, EditorialAssessment

    ok = reply({"assessments": [ROW]})
    client = client_for(ok, reply(DRAFT))
    (assessment,) = model.assess_editorial_pool(client, (SOURCE,), v2=True)
    assert (
        assessment.domain == Domain.AGENT_HARNESSES and not assessment.rejection_reason
    )
    brief = model.draft_candidate(client, SOURCE, v2=True)
    assert (
        brief["primary_source"] == URL
        and brief["experiment"] == DRAFT["practical_experiment"]
    )
    rank, draft = client.chat.completions.create.call_args_list
    for call in (rank, draft):
        assert call.kwargs["response_format"]["json_schema"]["strict"] is True
        assert URL not in call.kwargs["messages"][0]["content"]
    prompt = rank.kwargs["messages"][0]["content"]
    assert all(x.value in prompt for x in [*Domain, *Exclusion])
    assert (
        set(draft.kwargs["response_format"]["json_schema"]["schema"]["required"])
        == DRAFT.keys()
    )
    missing = dict(ROW)
    del missing["exclusion"]
    for response in [
        reply({"assessments": [missing]}),
        reply({"assessments": [ROW]}, refusal="no"),
    ]:
        with pytest.raises(ValueError):
            model.assess_editorial_pool(client_for(response), (SOURCE,), v2=True)
    for response in [
        reply({**DRAFT, "verified_primary_source": "https://example.com"}),
        reply(DRAFT, refusal="no"),
    ]:
        with pytest.raises(ValueError):
            model.draft_candidate(client_for(response), SOURCE, v2=True)
    with pytest.raises(ValueError):
        model.assess_editorial_pool(
            client, (PreparationEvidence("a" * 64, URL, SLOT, " "),), v2=True
        )
    with pytest.raises(ValueError):
        EditorialAssessment("candidate", None, True, True, 1, 1, True, NOW, "bad")


def stage(monkeypatch, ids, client, history=lambda _: set(), policy=None):
    model = api()
    monkeypatch.setattr(kv_client, "_kv_request", _MemoryRedis().request)
    candidates = [
        collection_store.Candidate(
            event, URL + str(index), SLOT, "direct", TEXT + " " + str(index)
        )
        for index, event in enumerate(ids)
    ]
    revisions = collection_store.save_collection(
        "offline", "primary", None, SLOT, "cursor", candidates
    )
    manifest = {
        "run": {"started_at": SLOT.isoformat(), "sources": ["primary"]},
        "observations": {
            "primary": {
                "status": "confirmed",
                "observed_at": SLOT.isoformat(),
                "revision_ids": revisions,
            }
        },
    }
    monkeypatch.setattr(preparation_stage, "read_run", lambda *_: manifest)
    if policy:
        from src.daily_snapshot import freeze_snapshot

        freeze_snapshot(
            "offline",
            NOW,
            {r: SLOT for r in revisions},
            {"primary": "confirmed"},
            policy,
        )

    def run():
        return model.run_editorial_preparation(
            "offline",
            NOW,
            client=client,
            collection_slots=[SLOT],
            expected_sources={"primary"},
            clock=lambda: NOW,
            read_delivered_identities=history,
        )

    result = run()
    state = preparation_state.read_preparation("offline", NOW.date())
    return result, state, run


def test_one_ready_revision_with_dedup_and_grounding_fallback(monkeypatch):
    rows = [
        ROW,
        dict(ROW, index=1, project_fit=False),
        dict(ROW, index=2, experiment=1),
    ]
    client = client_for(
        reply({"assessments": rows}),
        reply(dict(DRAFT, limitations="Needs 999 GB.")),
        reply(DRAFT),
    )
    result, state, again = stage(
        monkeypatch,
        ["sent", "tool-v1", "tool-v1", "tool-v2", "other"],
        client,
        lambda _: {"sent"},
    )
    assert result.status == "ready"
    meta = state["editorial"]
    assert (
        meta["policy_version"] == "v2_scope" and meta["focus_area"] == "agent-harnesses"
    )
    assert set(meta["decisions"].values()) == {
        "previously-delivered",
        "duplicate-event",
        "grounding-rejected",
        "selected",
        "lower-ranked",
    }
    assert set(meta["brief"]) == {*DRAFT, "verified_primary_source"}
    assert meta["grounding_report"]["deterministic_checks_passed"] is True
    assert meta["candidate_id"] == state["evidence_revision"]
    assert meta["decisions"][meta["candidate_id"]] == "selected"
    assert (
        meta["brief"]["verified_primary_source"] in state["payload"]
        and "999" not in state["payload"]
    )
    assert again().reason == "already_prepared"
    assert client.chat.completions.create.call_count == 3


def test_excluded_pool_and_sent_history_never_draft(monkeypatch):
    client = client_for(reply({"assessments": [dict(ROW, exclusion="generic-model")]}))
    result, state, again = stage(monkeypatch, ["one"], client)
    assert result.status == "skipped" and "payload" not in state
    assert list(state["editorial"]["decisions"].values()) == ["generic-model"]
    assert (
        again().reason == "already_prepared"
        and client.chat.completions.create.call_count == 1
    )
    for history, reason in [
        (lambda _: {"one"}, "previously_delivered"),
        (None, "event_history_unavailable"),
    ]:
        quiet = client_for()
        result, _, _ = stage(monkeypatch, ["one"], quiet, history)
        assert result.reason == reason
        quiet.chat.completions.create.assert_not_called()


@pytest.mark.parametrize(
    "problem", ["grounding", "timeout", "schema", "length", "policy"]
)
def test_v2_failures_and_bounded_attempts(monkeypatch, problem):
    rows = [dict(ROW, index=i) for i in range(3)]
    bad = reply(dict(DRAFT, limitations="Requires 999 GB."))
    second = {
        "timeout": TimeoutError(),
        "schema": reply({}),
        "length": reply(dict(DRAFT, limitations="word " * 1600)),
    }.get(problem, bad)
    client = client_for(reply({"assessments": rows}), second, bad, reply(DRAFT))
    result, state, _ = stage(
        monkeypatch,
        ["one", "two", "three"],
        client,
        policy="old" if problem == "policy" else None,
    )
    if problem == "policy":
        assert result.reason == "policy_mismatch" and state is None
        client.chat.completions.create.assert_not_called()
    elif problem == "grounding":
        assert (
            result.status == "skipped"
            and client.chat.completions.create.call_count == 3
        )
        assert (
            list(state["editorial"]["decisions"].values()).count("grounding-rejected")
            == 2
        )
    else:
        assert result.status == "failed" and result.reason == "draft_failed"
        assert "payload" not in state and client.chat.completions.create.call_count == 2


def test_v2_refuses_stale_policy_and_single_use_history(monkeypatch):
    client = client_for(reply({"assessments": [ROW]}), reply(DRAFT))
    result, state, again = stage(monkeypatch, ["event"], client)
    assert result.status == "ready"
    stale = {k: v for k, v in state.items() if k != "editorial"}
    monkeypatch.setattr(preparation_stage, "read_preparation", lambda *_: stale)
    assert again().reason == "policy_mismatch"
    monkeypatch.undo()
    result, _, _ = stage(
        monkeypatch, ["event"], client, history=lambda _: iter(["event"])
    )
    assert result.reason == "event_history_unavailable"
    assert client.chat.completions.create.call_count == 2


def test_v2_rejects_model_quote_from_another_candidate():
    model = api()
    other = PreparationEvidence(
        "b" * 64, URL, SLOT, "Only a generic model update is available.", "other"
    )
    client = client_for(reply({"assessments": [ROW, dict(ROW, index=1)]}))
    with pytest.raises(ValueError, match="support"):
        model.assess_editorial_pool(client, (SOURCE, other), v2=True)
