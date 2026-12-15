import importlib.util
from datetime import date
from unittest.mock import Mock

import pytest


_IDS = tuple(digit * 64 for digit in "abcd")
_URL = "https://example.org/notes"


def _revision(event, text="Representative evidence", *, truncated=False):
    return {
        "source_url": _URL,
        "published_at": "2026-12-15T06:00:00+00:00",
        "evidence": text,
        "canonical_id": event,
        "truncated": truncated,
    }


def _run(monkeypatch, revisions, archive, *, complete=True):
    assert importlib.util.find_spec("src.prepare_snapshot") is not None
    from src import prepare_snapshot
    from src.editorial_selection import EditorialAssessment

    # Inspect the exact assessments that would be requested. Reject that pool
    # off-domain so these tests exercise history before any drafting.
    def reject(evidence):
        return [
            EditorialAssessment(
                item.revision, None, True, True, 0, 1, False, item.published_at
            )
            for item in evidence
        ]

    assess, draft = Mock(side_effect=reject), Mock()
    monkeypatch.setattr(
        prepare_snapshot,
        "read_snapshot",
        lambda *_: {"id": "snapshot", "inputs": {"revisions": list(revisions)}},
    )
    monkeypatch.setattr(
        prepare_snapshot, "read_revision", lambda _, revision: revisions[revision]
    )
    result = prepare_snapshot.prepare_snapshot(
        "shadow",
        date(2026, 12, 15),
        collection_complete=complete,
        assess=assess,
        draft=draft,
        read_delivered_identities=archive,
    )
    draft.assert_not_called()
    return result, assess


def test_prepare_deduplicates_same_event_and_preserves_versioned_followups(monkeypatch):
    revisions = dict(
        zip(
            _IDS,
            [
                _revision("runtime:1.0"),
                _revision(
                    "runtime:2.0", "Longer but incomplete evidence", truncated=True
                ),
                _revision("runtime:2.0", "Complete evidence"),
                _revision("runtime:2.0:postmortem", "New finding"),
            ],
        )
    )
    archive = Mock(return_value={"runtime:1.0"})
    result, assess = _run(monkeypatch, revisions, archive)
    archive.assert_called_once_with("shadow")
    selected = assess.call_args.args[0]
    assert {row.revision for row in selected} == {_IDS[2], _IDS[3]}
    assert {row.canonical_id for row in selected} == {
        "runtime:2.0",
        "runtime:2.0:postmortem",
    }
    assert result.status == "skipped"


@pytest.mark.parametrize("complete, expected", [(True, "skipped"), (False, "failed")])
def test_prepare_classifies_an_empty_pool_after_history_filtering(
    monkeypatch, complete, expected
):
    archive = Mock(return_value=["previous"])
    result, assess = _run(
        monkeypatch, {_IDS[0]: _revision("previous")}, archive, complete=complete
    )
    assess.assert_not_called()
    assert result.status == expected and result.reason == "previously_delivered"

    archive.reset_mock()
    result, assess = _run(monkeypatch, {}, archive, complete=complete)
    archive.assert_not_called()
    assess.assert_not_called()
    assert result.status == expected and result.reason == "empty_collection"


@pytest.mark.parametrize(
    "record, archive, expected_reason",
    [
        (_revision("new"), Mock(side_effect=OSError), "event_history_unavailable"),
        (_revision("new"), Mock(return_value="new"), "event_history_unavailable"),
        (_revision("new"), Mock(return_value=[None]), "event_history_unavailable"),
        (_revision(None), Mock(return_value=[]), "event_history_unavailable"),
        (_revision(" invalid "), Mock(return_value=[]), "evidence_unavailable"),
        (
            _revision("new", truncated="true"),
            Mock(return_value=[]),
            "evidence_unavailable",
        ),
    ],
)
def test_prepare_fails_closed_with_unavailable_or_invalid_history(
    monkeypatch, record, archive, expected_reason
):
    result, assess = _run(monkeypatch, {_IDS[0]: record}, archive)
    assess.assert_not_called()
    assert result.status == "failed" and result.reason == expected_reason
