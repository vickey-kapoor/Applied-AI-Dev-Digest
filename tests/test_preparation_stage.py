import importlib.util
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

_CUTOFF = datetime(2026, 12, 15, 11, tzinfo=timezone.utc)
_SLOT = _CUTOFF - timedelta(hours=1)
_HISTORICAL = _SLOT - timedelta(hours=4)
_URL = "https://example.org/checkpoint"
_BRIEF = {
    "what_changed": "A runtime now resumes from a checkpoint.",
    "how_it_works": "The runtime reloads saved tool call identifiers.",
    "architecture": "Not stated.",
    "why_it_matters": "A replay can avoid resubmitting completed work.",
    "limitations": "The checkpoint must be readable.",
    "experiment": "Compare retry behavior with and without a checkpoint.",
    "primary_source": _URL,
}


@pytest.fixture
def setup(monkeypatch):
    if importlib.util.find_spec("src.preparation_stage") is None:
        return None
    from src import (
        collection_store,
        daily_snapshot,
        preparation_stage,
        preparation_state,
    )

    db = {}

    def create(key, value, ttl):
        assert ttl > 0
        if key in db:
            return False
        db[key] = json.dumps(value)
        return True

    def update(key, expected, value, ttl):
        if db.get(key) != expected:
            return False
        del db[key]
        return create(key, value, ttl)

    for module in (collection_store, daily_snapshot, preparation_state):
        monkeypatch.setattr(module, "kv_get_raw", db.get)
        monkeypatch.setattr(module, "kv_set_if_absent", create)
    for module in (collection_store, preparation_state):
        monkeypatch.setattr(module, "kv_compare_and_set", update)
    return preparation_stage, preparation_state, collection_store


def _manifest(slot, revision_ids=()):
    return {
        "run": {"started_at": slot.isoformat(), "sources": ["blog"]},
        "observations": {
            "blog": {
                "status": "confirmed",
                "observed_at": slot.isoformat(),
                "revision_ids": list(revision_ids),
            }
        },
    }


def _assess(evidence):
    from src.editorial_selection import Domain, EditorialAssessment

    return [
        EditorialAssessment(
            item.revision, Domain.RELIABILITY, True, True, 2, 2, True, item.published_at
        )
        for item in evidence
    ]


def _run(module, **overrides):
    return module.run_preparation(
        "shadow",
        _CUTOFF,
        **{
            "collection_slots": [_SLOT],
            "expected_sources": {"blog"},
            "policy_version": "policy-v1",
            "verifier_version": "verify-v1",
            "lease_for": timedelta(minutes=5),
            "clock": lambda: _CUTOFF,
            "assess": _assess,
            "draft": lambda _: _BRIEF,
            "read_delivered_identities": lambda _: set(),
            **overrides,
        },
    )


def _candidate(storage):
    candidate = storage.Candidate(
        "tool-runtime",
        _URL,
        _SLOT,
        "direct",
        "Checkpoint state saves tool call identifiers.",
    )
    return storage.save_collection(
        "shadow", "blog", None, _SLOT, "cursor", [candidate]
    )[0]


def test_preparation_publishes_verified_payload_once(setup, monkeypatch):
    assert setup is not None
    stage, state, storage = setup
    revision = _candidate(storage)
    manifest = Mock(return_value=_manifest(_SLOT, [revision]))
    monkeypatch.setattr(stage, "read_run", manifest)
    draft = Mock(return_value=_BRIEF)
    ready = _run(
        stage,
        draft=draft,
        collection_slots=[_CUTOFF + timedelta(minutes=1), _SLOT, _SLOT],
    )
    assert ready.status == "ready"
    data = state.read_preparation("shadow", _CUTOFF.date())
    assert data["status"] == "ready" and data["evidence_revision"] == revision
    assert data["verifier_version"] == "verify-v1"
    assert data["snapshot_id"] == ready.snapshot_id
    assert _URL in data["payload"]
    manifest.assert_called_once_with("shadow", stage.collection_run_id(_SLOT))
    assert _run(stage, draft=draft).reason == "already_prepared"
    draft.assert_called_once()


def test_preparation_retains_frozen_incomplete_coverage_on_retry(setup, monkeypatch):
    assert setup is not None
    stage, state, _ = setup

    def earlier_only(_, run_id):
        if run_id == stage.collection_run_id(_HISTORICAL):
            return _manifest(_HISTORICAL)
        return None

    manifest = Mock(side_effect=earlier_only)
    monkeypatch.setattr(stage, "read_run", manifest)
    result = _run(
        stage,
        collection_slots=[_SLOT, _HISTORICAL],
        expected_sources={"blog", "another"},
    )
    assert result.status == "failed"
    data = state.read_preparation("shadow", _CUTOFF.date())
    assert data["reason"] == "empty_collection"

    manifest.reset_mock()
    manifest.side_effect = RuntimeError("must reuse frozen coverage")
    assert _run(stage, expected_sources={"blog"}).status == "failed"
    manifest.assert_not_called()
    assert state.read_preparation("shadow", _CUTOFF.date())["attempts"] == 2


def test_preparation_stores_a_clean_empty_day_as_terminal_skip(setup, monkeypatch):
    assert setup is not None
    stage, state, _ = setup
    monkeypatch.setattr(stage, "read_run", Mock(return_value=_manifest(_SLOT)))
    result = _run(stage)
    assert result.status == "skipped" and result.reason == "empty_collection"
    assert state.read_preparation("shadow", _CUTOFF.date())["status"] == "skipped"
    assert _run(stage).reason == "already_prepared"


def test_preparation_does_no_work_early_on_bad_manifests_or_with_lost_lease(
    setup, monkeypatch
):
    assert setup is not None
    stage, _, _ = setup
    manifest = Mock(return_value=_manifest(_HISTORICAL))
    monkeypatch.setattr(stage, "read_run", manifest)
    assert (
        _run(stage, clock=lambda: _CUTOFF - timedelta(seconds=1)).reason
        == "before_cutoff"
    )
    manifest.assert_not_called()
    assert _run(stage).reason == "snapshot_or_lease_unavailable"
    invalid = _manifest(_SLOT)
    invalid["run"]["sources"] = []
    manifest.return_value = invalid
    assert _run(stage).reason == "snapshot_or_lease_unavailable"
    manifest.return_value = _manifest(_SLOT)
    monkeypatch.setattr(stage, "acquire_preparation", Mock(return_value=None))
    assert _run(stage).reason == "preparation_owned"
    with pytest.raises(ValueError, match="configuration"):
        _run(stage, policy_version="")


def test_preparation_records_only_safe_reasons_and_respects_expired_leases(
    setup, monkeypatch
):
    assert setup is not None
    stage, state, _ = setup
    monkeypatch.setattr(stage, "read_run", Mock(return_value=_manifest(_SLOT)))
    from src.prepare_snapshot import PreparationResult

    prepare = Mock(
        return_value=PreparationResult("failed", "do not store private diagnostic")
    )
    monkeypatch.setattr(stage, "prepare_snapshot", prepare)
    result = _run(stage)
    assert result.reason == "preparation_failed"
    assert (
        state.read_preparation("shadow", _CUTOFF.date())["reason"]
        == "preparation_failed"
    )

    prepare.side_effect = RuntimeError("do not expose adapter failure")
    result = _run(stage)
    assert result.reason == "preparation_failed"

    prepare.side_effect = None
    prepare.return_value = PreparationResult(
        "skipped", "empty_collection", "wrong-snapshot"
    )
    assert _run(stage).reason == "snapshot_changed"
    prepare.return_value = PreparationResult("skipped", "invalid user text")
    clock = Mock(side_effect=[_CUTOFF, _CUTOFF, _CUTOFF + timedelta(minutes=5)])
    assert _run(stage, clock=clock).reason == "lease_lost"

    def later():
        return _CUTOFF + timedelta(minutes=6)

    monkeypatch.setattr(
        stage, "record_skip", Mock(side_effect=OSError("credential text"))
    )
    assert _run(stage, clock=later).reason == "outcome_write_unconfirmed"
