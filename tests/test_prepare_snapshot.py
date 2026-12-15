import importlib.util
from datetime import date, datetime
from unittest.mock import Mock

import pytest

_DAY = date(2026, 12, 15)
_REVISIONS = tuple(char * 64 for char in "abc")
_URL = "https://example.org/checkpoints"
_TIMESTAMP = "2026-12-15T06:00:00+00:00"
_BRIEF = {
    "what_changed": "A runtime now resumes from a checkpoint.",
    "how_it_works": "The runtime reloads saved tool call identifiers.",
    "architecture": "Not stated.",
    "why_it_matters": "A replay can avoid resubmitting completed work.",
    "limitations": "The checkpoint must be readable.",
    "experiment": "Compare retries with and without the checkpoint.",
    "primary_source": _URL,
}


@pytest.fixture
def module(monkeypatch):
    if importlib.util.find_spec("src.prepare_snapshot") is None:
        return None
    from src import prepare_snapshot

    monkeypatch.setattr(
        prepare_snapshot,
        "read_snapshot",
        Mock(return_value={"id": "test", "inputs": {"revisions": list(_REVISIONS)}}),
    )
    monkeypatch.setattr(
        prepare_snapshot,
        "read_revision",
        Mock(
            return_value={
                "source_url": _URL,
                "published_at": _TIMESTAMP,
                "evidence": "Checkpoints record tool call identifiers. Storage uses 64 GB.",
            }
        ),
    )
    return prepare_snapshot


def _assess(evidence):
    from src.editorial_selection import Domain, EditorialAssessment

    return [
        EditorialAssessment(
            item.revision, Domain.RELIABILITY, True, True, 2, 2, True, item.published_at
        )
        for item in evidence
    ]


def _run(module, draft=None, *, complete=True, assess=_assess):
    assert module is not None, (
        "Preparation from a frozen snapshot has not been implemented"
    )
    return module.prepare_snapshot(
        "shadow",
        _DAY,
        collection_complete=complete,
        assess=assess,
        draft=draft or Mock(return_value=_BRIEF),
    )


@pytest.mark.parametrize("first", ["supported", "unsupported", "malformed", "timeout"])
def test_prepare_only_retries_explicitly_ranked_candidates(module, first):
    if first == "supported":
        proposed = _BRIEF
    elif first == "unsupported":
        proposed = {**_BRIEF, "architecture": "Storage uses 999 GB."}
    elif first == "malformed":
        proposed = {}
    else:
        proposed = TimeoutError()
    draft = Mock(side_effect=[proposed, _BRIEF])
    result = _run(module, draft, complete=False)
    expected = _REVISIONS[: 1 if first == "supported" else 2]
    assert result.status == "ready"
    assert result.snapshot_id == "test"
    assert result.attempted == expected
    assert result.brief.evidence_revision == expected[-1]
    assert [call.args[0].revision for call in draft.call_args_list] == list(expected)


@pytest.mark.parametrize(
    "proposed, complete, expected",
    [
        ({**_BRIEF, "architecture": "Storage uses 999 GB."}, True, "skipped"),
        ({**_BRIEF, "architecture": "Storage uses 999 GB."}, False, "failed"),
        ({}, True, "failed"),
        (TimeoutError(), True, "failed"),
    ],
)
def test_prepare_never_tries_a_third_candidate(module, proposed, complete, expected):
    draft = Mock(side_effect=[proposed, proposed, _BRIEF])
    result = _run(module, draft, complete=complete)
    assert result.status == expected
    assert result.brief is None
    assert result.attempted == _REVISIONS[:2]
    assert draft.call_count == 2


def test_prepare_distinguishes_operational_failures_from_empty_pool(module):
    assert module is not None
    assess, draft = Mock(), Mock()

    def run(complete):
        return _run(module, draft, complete=complete, assess=assess)

    module.read_revision.return_value["evidence"] = ""
    assert run(True).reason == "evidence_unavailable"
    module.read_revision.return_value["evidence"] = "evidence"
    module.read_revision.return_value["published_at"] = "2026-12-15"
    assert run(True).reason == "evidence_unavailable"
    module.read_revision.return_value["published_at"] = 42
    assert run(True).reason == "evidence_unavailable"
    module.read_revision.side_effect = OSError
    assert run(True).reason == "evidence_unavailable"

    module.read_snapshot.return_value["inputs"]["revisions"] = []
    assert run(False).status == "failed"
    assert run(True).status == "skipped"
    module.read_snapshot.return_value = None
    assert run(True).reason == "snapshot_missing"
    assess.assert_not_called()
    draft.assert_not_called()


def test_prepare_rejects_incomplete_assessment_and_altered_timestamps(module):
    def changed_time(evidence):
        from dataclasses import replace

        result = _assess(evidence)
        result[0] = replace(
            result[0], published_at=datetime.fromisoformat("2026-12-14T06:00:00+00:00")
        )
        return result

    draft = Mock()
    for assess in (changed_time, lambda evidence: _assess(evidence)[:1]):
        result = _run(module, draft, assess=assess)
        assert result.status == "failed"
        assert result.reason == "assessment_failed"
    draft.assert_not_called()
